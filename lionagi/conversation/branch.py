"""`Branch`, one conversation with a model (ADR-0158).

A Branch keeps the conversation as messages that a caller may read, add to, edit and remove. A chat runs on
the runtime of `lionagi.runtime`, which is loaded when the first one starts.
"""

from __future__ import annotations

import asyncio
import warnings
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping
from contextlib import aclosing
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, overload
from uuid import UUID

from pydantic import BaseModel, JsonValue, PrivateAttr, field_serializer

from lionagi._deprecation import KEPT_USE_REMOVAL_RELEASE
from lionagi.config import settings
from lionagi.ln import is_coro_func, json_dumps, json_loads
from lionagi.ln._utils import quick_factory
from lionagi.protocols.generic import (
    ID,
    DataLogger,
    DataLoggerConfig,
    Element,
    Log,
)
from lionagi.protocols.messages import (
    AssistantResponse,
    Instruction,
    MessageRole,
    RoledMessage,
    SenderRecipient,
    System,
)

from ._messages import Messages, _instruction_of, _system_of
from ._models import Models, named
from ._saved import made, stored
from ._slots import Slots

if TYPE_CHECKING:
    from pandas import DataFrame

    from lionagi.ln import AlcallParams
    from lionagi.operations.fields import ActionResponseModel, Instruct
    from lionagi.operations.types import ChatParam, Middle
    from lionagi.protocols.action.lion_tool import LionTool
    from lionagi.protocols.action.tool import FuncTool, Tool, ToolRef
    from lionagi.protocols.context_providers import ContextProviderRegistry, ProviderReport
    from lionagi.protocols.memory import MemoryStore
    from lionagi.protocols.messages import ActionRequest
    from lionagi.runtime.actor import Actor, AfterFn, Backend, BeforeFn
    from lionagi.runtime.bus import Event
    from lionagi.runtime.runstore import RunStore
    from lionagi.session.control import LoopControl, LoopDirective

    from ._budget import TokenBudget
    from ._chat import Admission, BeforeModelFn, Held
    from ._models import Model
    from ._tools import Tools
    from ._turns import Turn
    from .model import iModel

__all__ = ("Branch", "run_store")

_RUNS_KEPT = 4  # earlier runs a chat looks for the beginning of its conversation in
_1X = "lionagi.session.branch.Branch"  # the class a Branch saved by lionagi 1.x names
# what `get_operation` finds here, each with a run of its own
_OPERATIONS = frozenset(
    "chat chat_and_record communicate parse interpret run act operate ReAct ReActStream".split()
)
# what a saved Branch holds beside its fields
_SAVED = ("messages", "logs", "system", "log_config", "chat_model", "parse_model")


def _view_of(view: Any) -> list[UUID]:
    """The ids of a stored view: a list of them, or the dict a lionagi 1.x `Progression` was saved as."""
    if isinstance(view, Mapping):
        view = view.get("order") or ()
    if isinstance(view, str | bytes) or not isinstance(view, Iterable):
        raise TypeError(f"a view is a list of message ids, not {type(view).__name__}")
    return [uid if isinstance(uid, UUID) else UUID(str(uid)) for uid in view]


def run_store(store: Any) -> RunStore | None:
    """`store` as given, when it can keep runs."""
    if store is not None:
        from lionagi.runtime.runstore import RunStore

        if not isinstance(store, RunStore):
            raise TypeError(f"store keeps runs as a RunStore does, and {store!r} is none")
    return store


class Branch(Element):
    """One conversation: its messages, the model that answers it and the calls it made.

    `chat_model` is an `iModel`, a `"provider/model"` text, the dict an `iModel` serializes to, or a backend:
    a function from the messages to the model's reply. Left out, it is the model the settings name, and
    `parse_model` is the chat model unless one is given. `tools` are functions, pydantic models or `LionTool`s
    an operation may offer the model; a chat offers none. `store` keeps the record of every chat, and
    `memory` what a program remembers beside the messages. A Branch that is given none shares its Session's,
    or has its own in memory.

    `on_turn` is called with each finished `Turn` of the conversation the Branch records: what was asked,
    before the model is, and then the model's answer. It may be async. A call it raises in goes no further, so
    a program that keeps the conversation elsewhere never goes on without having kept it. It is this
    Branch's alone: a clone has none, and it is not saved.

    `privileges` are what the Branch may do of what a `Handler` among its tools requires. A call of a tool that
    requires another is refused. A clone has the same ones, and they are not saved.

    The calls on one Branch run one at a time, in the order they were made. Use a Branch each for work that
    is to run at the same time.
    """

    user: SenderRecipient | None = None
    name: str | None = None

    _messages: Messages = PrivateAttr()
    _log_manager: DataLogger = PrivateAttr()
    _models: Models = PrivateAttr()
    _tools: Tools | None = PrivateAttr(None)
    _memory: MemoryStore | None = PrivateAttr(None)
    # what a Session gives its Branches: its before, after and before_model hooks, what is called with each
    # event of the actor's bus, and what ends that
    _shared: tuple[list[BeforeFn], list[AfterFn], list[BeforeModelFn]] = PrivateAttr(
        default_factory=quick_factory(lambda: ([], [], []))
    )
    _model_befores: list[BeforeModelFn] = PrivateAttr([])
    _heard_by: Callable[[Event], None] | None = PrivateAttr(None)
    _unheard: Callable[[], None] | None = PrivateAttr(None)
    _owning_session_id: Any = PrivateAttr(None)
    _operations: dict[str, Callable[..., Any]] = PrivateAttr({})
    _loop_control: LoopControl | None = PrivateAttr(None)
    _context_providers: Any = PrivateAttr(None)
    _last_context_report: ContextVar[Any] = PrivateAttr(
        default_factory=quick_factory(lambda: ContextVar("last_context_report", default=None))
    )
    _last_context_report_fallback: Any = PrivateAttr(None)
    # what a chat runs on: the store of its runs, the actor that has them, made at the first chat, the
    # earlier runs whose entries a later one may replay, and whose turn it is
    _store: RunStore | None = PrivateAttr(None)
    _store_from: Callable[[], RunStore] | None = PrivateAttr(None)  # the Session's, without one
    _privileges: frozenset[str] = PrivateAttr(frozenset())
    _actor: Actor | None = PrivateAttr(None)
    _ran: bool = PrivateAttr(False)  # whether a run was opened, so its store is the one to keep
    _earlier: deque[Held] = PrivateAttr(
        default_factory=quick_factory(lambda: deque(maxlen=_RUNS_KEPT))
    )
    _turns: Slots = PrivateAttr(default_factory=quick_factory(lambda: Slots(1)))
    _lent: list[tuple[Admission, Slots]] = PrivateAttr([])
    # who is told of each finished turn, one at a time, and the task it is told in
    _on_turn: Callable[[Turn], Any] | None = PrivateAttr(None)
    _telling: Slots = PrivateAttr(default_factory=quick_factory(lambda: Slots(1)))
    _hearing: asyncio.Task[Any] | None = PrivateAttr(None)

    def __init__(
        self,
        *,
        user: SenderRecipient | None = None,
        name: str | None = None,
        messages: Iterable[RoledMessage] | Mapping[str, Any] | None = None,
        system: System | JsonValue = None,
        system_sender: SenderRecipient | None = None,
        chat_model: Model | None = None,
        parse_model: Model | None = None,
        tools: FuncTool | LionTool | list[FuncTool | LionTool] | None = None,
        log_config: DataLoggerConfig | dict[str, Any] | None = None,
        system_datetime: bool | str | None = None,
        system_template: Any = None,
        system_template_context: dict[str, Any] | None = None,
        logs: Iterable[Log] | Mapping[str, Any] | None = None,
        use_lion_system_message: bool = False,
        memory: MemoryStore | None = None,
        store: RunStore | None = None,
        on_turn: Callable[[Turn], Any] | None = None,
        privileges: Iterable[str] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(user=user, name=name, **kwargs)
        for given, value in (
            ("system_template", system_template),
            ("system_template_context", system_template_context),
        ):
            if value is not None:
                warnings.warn(
                    f"{given} is deprecated and has no effect. Template rendering has been removed "
                    "from the message system. This parameter will be removed in lionagi "
                    f"{KEPT_USE_REMOVAL_RELEASE}.",
                    DeprecationWarning,
                    stacklevel=2,
                )

        self._memory = memory
        if isinstance(privileges, str):
            raise TypeError(f"privileges are names, each an item: pass ({privileges!r},) for one")
        self._privileges = frozenset(privileges)
        self._messages = Messages.read(messages)
        self._messages._added.append(self._track_message_in_view)
        self._messages._rewritten.append(self._sync_view_with_pile)
        if system or system_datetime or use_lion_system_message:
            if use_lion_system_message:
                from lionagi.session.prompts import LION_SYSTEM_MESSAGE

                own = f"Developer Prompt: {system}" if system else ""
                system = f"{LION_SYSTEM_MESSAGE}\n\n{own}".strip()
            self._messages.set_system(
                _system_of(
                    system,
                    system_datetime=system_datetime,
                    recipient=self.id,
                    sender=system_sender or self.user or MessageRole.SYSTEM,
                )
            )

        self._models = Models(chat_model, parse_model)
        if tools:
            self.register_tools(tools)
        if log_config:
            if isinstance(log_config, dict):
                log_config = DataLoggerConfig(**log_config)
            self._log_manager = DataLogger.from_config(log_config, logs=logs)
        else:
            self._log_manager = DataLogger(**settings.LOG_CONFIG, logs=logs)
        self._store = run_store(store)
        if on_turn is not None and not callable(on_turn):
            raise TypeError(
                f"on_turn is called with each finished turn, and {on_turn!r} is no function"
            )
        self._on_turn = on_turn

    @property
    def msgs(self) -> Messages:
        """The messages, and where one is added or removed."""
        return self._messages

    @property
    def messages(self) -> tuple[RoledMessage, ...]:
        """The messages, in order. Whether one is here is asked of `msgs`: `message_id in branch.msgs`."""
        return self._messages.messages

    @property
    def system(self) -> System | None:
        return self._messages.system

    @property
    def progression(self) -> tuple[UUID, ...]:
        """The ids of the messages a chat shows its model, in order: all of them, or those kept in
        `metadata["current_progression"]`, a list of ids, by a program that folds a long conversation."""
        view = self.metadata.get("current_progression")
        return self._messages.progression if view is None else tuple(view)

    @property
    def logs(self) -> tuple[Log, ...]:
        """One `Log` per model call: the model, the usage, the cost and how the call ended, with the ids of
        its run and its call. What was sent is in the run's record."""
        return self._log_manager.logs

    def dump_logs(self, clear: bool = True, persist_path: Any = None) -> None:
        """Writes the logs to `persist_path`, or where `log_config` says."""
        self._log_manager.dump(clear=clear, persist_path=persist_path)

    async def adump_logs(self, clear: bool = True, persist_path: Any = None) -> None:
        await self._log_manager.adump(clear=clear, persist_path=persist_path)

    async def __aenter__(self) -> Branch:
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Writes the logs when `log_config` names a directory for them."""
        if self._log_manager._config.persist_dir is not None:
            await self._log_manager.adump(clear=True)

    @property
    def mdls(self) -> Models:
        return self._models

    @property
    def chat_model(self) -> iModel | Backend:
        return self._models.chat

    @chat_model.setter
    def chat_model(self, value: Model | None) -> None:
        self._models.register_imodel("chat", value)

    @property
    def parse_model(self) -> iModel | Backend:
        """The model a structured answer is repaired with: the chat model unless one was given."""
        return self._models.parse

    @parse_model.setter
    def parse_model(self, value: Model | None) -> None:
        self._models.register_imodel("parse", value)

    @property
    def token_budget(self) -> TokenBudget:
        """How much of the chat model's context window the messages a chat shows take, as counted here."""
        from ._budget import token_budget

        return token_budget(self)

    @property
    def tools(self) -> dict[str, Tool]:
        """The tools by name."""
        return self._action_manager.registry

    def register_tools(
        self, tools: FuncTool | LionTool | list[FuncTool | LionTool], update: bool = False
    ) -> None:
        """Adds one tool or a list of them. A name that is taken is refused unless `update` is true."""
        from lionagi.protocols.action.lion_tool import LionTool

        for tool in tools if isinstance(tools, list) else [tools]:
            if isinstance(tool, type) and issubclass(tool, LionTool):
                tool = tool()
            if isinstance(tool, LionTool):
                tool = tool.to_tool()
            self._action_manager.register_tool(tool, update=update)

    @property
    def _action_manager(self) -> Tools:
        if self._tools is None:
            from ._tools import Tools

            self._tools = Tools(self)
        return self._tools

    @property
    def actor(self) -> Actor:
        """What runs this Branch's chats, operations and tools. Its `bus` tells what happens on this Branch."""
        from ._chat import actor_of

        return actor_of(self)

    def before(self, fn: BeforeFn) -> BeforeFn:
        """Calls `fn(run, call, arguments)` before each tool call, with the validated arguments. It lets the call
        be made by returning None, refuses it by returning the reason, which the model reads, and changes the
        arguments by returning a dict of them. One that raises refuses. A decorator, and `fn` may be async.

        The Session's are asked first. A clone has the same ones."""
        return self.actor.before(fn)

    def after(self, fn: AfterFn) -> AfterFn:
        """Calls `fn(run, call, arguments, result)` after each tool that ran, whether it failed or not. It keeps
        the result by returning None and replaces it by returning another `Result`. When it raises, the result
        stands. A decorator, and `fn` may be async."""
        return self.actor.after(fn)

    @property
    def model_befores(self) -> list[BeforeModelFn]:
        """The functions given to `before_model`, in the order they are asked."""
        return self._model_befores

    def before_model(self, fn: BeforeModelFn) -> BeforeModelFn:
        """Calls `fn(run, model, messages)` before each request this Branch makes to a model, whichever operation
        makes it and whichever model it names. It lets the request go by returning None, and refuses it by
        returning the reason or by raising: the operation raises a `RequestRefusedError` and the model is not
        asked. A decorator, and `fn` may be async.

        The Session's are asked first. A clone has the same ones."""
        self._model_befores.append(fn)
        return fn

    @property
    def memory(self) -> MemoryStore:
        if self._memory is None:
            from lionagi.protocols.memory import InMemoryStore

            self._memory = InMemoryStore()
        return self._memory

    @property
    def providers(self) -> ContextProviderRegistry:
        """What is asked for context before each chat, and shown with the system message."""
        if self._context_providers is None:
            from lionagi.protocols.context_providers import ContextProviderRegistry

            self._context_providers = ContextProviderRegistry()
        return self._context_providers

    @property
    def last_context_report(self) -> ProviderReport | None:
        """What the context providers gave this task's last chat, or else the last chat of any task. Without
        a system message none is asked, and the report names each as skipped."""
        report = self._last_context_report.get()
        return self._last_context_report_fallback if report is None else report

    def _track_message_in_view(self, message: Any) -> None:
        """A new message enters the view a program curates, or the model would never be shown it."""
        view = self.metadata.get("current_progression")
        if view is not None and message.id not in view:
            view.append(message.id)

    def _sync_view_with_pile(self) -> None:
        """The view names only messages the Branch still has, each once, the system message first."""
        view = self.metadata.get("current_progression")
        if view is None:
            return
        system = None if self.system is None else self.system.id
        kept = list(dict.fromkeys(uid for uid in view if uid in self._messages and uid != system))
        view[:] = kept if system is None else [system, *kept]

    # --- an order to the operation that is running ---------------------------------------------

    def control(self, directive: LoopDirective, *, reason: str | None = None) -> None:
        """Leaves a directive for the operation that is running, in the place of an earlier one."""
        from lionagi.session.control import LoopControl

        self._loop_control = LoopControl(directive, reason)

    def poll_control(self) -> LoopControl | None:
        """The directive left last, once."""
        left, self._loop_control = self._loop_control, None
        return left

    # --- copies -------------------------------------------------------------------------------

    def clone(self, sender: ID.Ref | None = None) -> Branch:
        """A Branch with a copy of the messages and with the same tools and models. The copies are from
        `sender`, or from this Branch, which `metadata["clone_from"]` of the clone is. It has a record of its
        own."""
        from ._clone import cloned

        return cloned(self, sender)

    async def aclone(self, sender: ID.Ref | None = None) -> Branch:
        """`clone`. Adding a message awaits nothing, so no other task changes the messages while it copies them."""
        return self.clone(sender)

    def to_df(self, *, progression: Iterable[UUID | str] | None = None) -> DataFrame:
        """The messages as a table: all of them, or those of `progression`."""
        import pandas as pd

        from lionagi.protocols.messages.base import MESSAGE_FIELDS

        order = self._messages.progression if progression is None else progression
        held = [self._messages.get(uid).to_dict() for uid in order if uid in self._messages]
        frame = pd.DataFrame(held)
        return frame[list(MESSAGE_FIELDS)] if held else frame.reindex(columns=list(MESSAGE_FIELDS))

    def to_dict(
        self,
        mode: Literal["python", "json", "db"] = "python",
        db_meta_key: str | None = None,
        include_request_options: bool = False,
        include_logs: bool = True,
        include_log_config: bool = False,
        include_processor_config: bool = False,
        **kw: Any,
    ) -> dict[str, Any]:
        """The Branch as data: its messages, its logs and a description of its models, with no key in it. Its
        tools and its runs are not in it; a `store` keeps those. A model's description holds its options and
        its concurrency limit always, so the two arguments that ask 1.x for them change nothing."""
        if mode in ("json", "db"):  # the fields alone: `to_json` of a Branch writes all of this
            data = json_loads(super().to_json(decode=False, **kw))
        else:
            data = super().to_dict(mode=mode, **kw)
        if mode == "db":
            data[db_meta_key or "node_metadata"] = data.pop("metadata", {})
        data["messages"] = self._messages.saved(mode=mode)
        if include_logs and self.logs:
            data["logs"] = self._log_manager.to_dict(mode=mode)
        if self.system is not None:
            data["system"] = self.system.to_dict(mode=mode)
        if include_log_config:
            data["log_config"] = self._log_manager._config.model_dump()
        return data | self._models.described()

    def to_json(self, decode: bool = True, **kw: Any) -> str:
        """What `to_dict` writes, as text, or as bytes with `decode=False`."""
        kw.pop("mode", None)
        return json_dumps(self.to_dict(mode="json", **kw), decode=decode, check_non_finite=True)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        chat_model: Model | None = None,
        parse_model: Model | None = None,
    ) -> Branch:
        """The Branch `to_dict` wrote, by this version or by lionagi 1.x.

        `data` is trusted input. A model given here takes the place of the stored one, and has to be given
        for a Branch whose model was a backend. A stored model chooses no key and no program
        (`iModel.from_dict`). What does not fit is refused by the names of its fields, without its values.
        """
        known = stored(cls, data, _1X)
        if isinstance(metadata := known.get("metadata"), dict):
            if (view := metadata.get("current_progression")) is not None:
                metadata["current_progression"] = _view_of(view)
        if "messages" in known:
            known.pop("system", None)  # it is one of them
        given = {"chat_model": chat_model, "parse_model": parse_model}
        known.update((name, model) for name, model in given.items() if model is not None)
        branch = made(cls, known, *_SAVED)
        branch._sync_view_with_pile()  # the stored view may name a message that is not stored
        return branch

    @field_serializer("user")
    def _write_user(self, user: Any) -> str | None:
        return str(user) if user else None

    @field_serializer("metadata")
    def _write_metadata(self, metadata: dict[str, Any]) -> dict[str, Any]:
        """A clone writes of the Branch it was made from who that is. One that was read back has that already."""
        source = metadata.get("clone_from")
        if not isinstance(source, Branch):
            return metadata
        return metadata | {
            "clone_from": {
                "id": str(source.id),
                "user": str(source.user),
                "created_at": source.created_at,
                "progression": [str(uid) for uid in source.msgs.progression],
            }
        }

    # --- asking the model ---------------------------------------------------------------------

    @overload
    async def chat(
        self,
        instruction: Instruction | JsonValue = ...,
        guidance: JsonValue = ...,
        context: JsonValue = ...,
        sender: ID.Ref | None = ...,
        recipient: ID.Ref | None = ...,
        request_fields: list[str] | dict[str, JsonValue] | None = ...,
        response_format: type[BaseModel] | BaseModel | None = ...,
        progression: ID.IDSeq | None = ...,
        imodel: Model | None = ...,
        tool_schemas: list[dict[str, Any]] | None = ...,
        images: list[Any] | None = ...,
        image_detail: Literal["low", "high", "auto"] | None = ...,
        plain_content: str | None = ...,
        return_ins_res_message: Literal[False] = ...,
        **kwargs: Any,
    ) -> str: ...

    @overload
    async def chat(
        self,
        instruction: Instruction | JsonValue = ...,
        guidance: JsonValue = ...,
        context: JsonValue = ...,
        sender: ID.Ref | None = ...,
        recipient: ID.Ref | None = ...,
        request_fields: list[str] | dict[str, JsonValue] | None = ...,
        response_format: type[BaseModel] | BaseModel | None = ...,
        progression: ID.IDSeq | None = ...,
        imodel: Model | None = ...,
        tool_schemas: list[dict[str, Any]] | None = ...,
        images: list[Any] | None = ...,
        image_detail: Literal["low", "high", "auto"] | None = ...,
        plain_content: str | None = ...,
        *,
        return_ins_res_message: Literal[True],
        **kwargs: Any,
    ) -> tuple[Instruction, AssistantResponse]: ...

    @overload
    async def chat(
        self,
        instruction: Instruction | JsonValue = ...,
        guidance: JsonValue = ...,
        context: JsonValue = ...,
        sender: ID.Ref | None = ...,
        recipient: ID.Ref | None = ...,
        request_fields: list[str] | dict[str, JsonValue] | None = ...,
        response_format: type[BaseModel] | BaseModel | None = ...,
        progression: ID.IDSeq | None = ...,
        imodel: Model | None = ...,
        tool_schemas: list[dict[str, Any]] | None = ...,
        images: list[Any] | None = ...,
        image_detail: Literal["low", "high", "auto"] | None = ...,
        plain_content: str | None = ...,
        return_ins_res_message: bool = ...,
        **kwargs: Any,
    ) -> str | tuple[Instruction, AssistantResponse]: ...

    async def chat(
        self,
        instruction: Instruction | JsonValue = None,
        guidance: JsonValue = None,
        context: JsonValue = None,
        sender: ID.Ref | None = None,
        recipient: ID.Ref | None = None,
        request_fields: list[str] | dict[str, JsonValue] | None = None,
        response_format: type[BaseModel] | BaseModel | None = None,
        progression: ID.IDSeq | None = None,
        imodel: Model | None = None,
        tool_schemas: list[dict[str, Any]] | None = None,
        images: list[Any] | None = None,
        image_detail: Literal["low", "high", "auto"] | None = None,
        plain_content: str | None = None,
        return_ins_res_message: bool = False,
        **kwargs: Any,
    ) -> str | tuple[Instruction, AssistantResponse]:
        """Asks the model `instruction` after the conversation so far, and returns its answer.

        Nothing is added to the Branch; `chat_and_record` adds both. `progression` shows the model another
        choice of the messages. Any other keyword is an option of the request, over the model's own.

        `plain_content` is sent as it is, in place of everything else the instruction holds. The system message
        is shown inside the first instruction of a conversation, so one that has `plain_content` is sent without
        it. What a context provider adds is put before the plain content.
        """
        from lionagi.operations._guards import refuse_operable

        from ._chat import admitted, chat

        refuse_operable(response_format)
        _count_shown(kwargs.pop("include_token_usage_to_model", False))
        record = kwargs.pop("_record", False)
        async with admitted(self):
            asked = _instruction_of(
                instruction,
                guidance=guidance,
                context=context,
                sender=sender or self.user or "user",
                recipient=recipient or self.id,
                response_format=response_format or request_fields,
                # an empty one would erase what an Instruction given here holds
                tool_schemas=tool_schemas or None,
                images=images or None,
                image_detail=image_detail or ("auto" if images else None),
                plain_content=plain_content or None,
            )
            answer = await chat(
                self,
                asked,
                progression=progression,
                model=named(imodel, made=True),
                options=kwargs,
                record=record,
            )
        return (asked, answer) if return_ins_res_message else answer.response

    def get_operation(self, operation: str) -> Callable[..., Any] | None:
        """The operation of that name: a method of this Branch, or else a function registered with its Session.
        What such a function asks this Branch's model is part of one run, the operation's."""
        call = getattr(self, operation, None)
        if operation in _OPERATIONS:
            return call
        if call is None:
            call = self._operations.get(operation)
        return partial(self._registered, operation, call) if is_coro_func(call) else call

    async def _registered(
        self, name: str, call: Callable[..., Awaitable[Any]], /, *args: Any, **kwargs: Any
    ) -> Any:
        from ._operation import named_operation

        return await named_operation(
            self, name, kwargs or args or None, lambda: call(*args, **kwargs)
        )

    async def chat_and_record(
        self, instruction: Instruction | JsonValue = None, **kwargs: Any
    ) -> str:
        """`chat`, and then the instruction and the answer are the Branch's next two messages. A chat that
        fails adds none."""
        kwargs.update(return_ins_res_message=True, _record=True)
        _, answer = await self.chat(instruction, **kwargs)
        return answer.response

    async def _turn(
        self,
        instruction: Instruction | JsonValue,
        param: ChatParam,
        *,
        record: bool = False,
        defaults: Mapping[str, Any] | None = None,
    ) -> tuple[Instruction, AssistantResponse]:
        """One model turn of an operation (ADR-0159 D1): what was asked and the answer, which are the Branch's
        next two messages with `record`. `defaults` are options for a model that takes any."""
        from ._chat import chat, iModel

        asked, given = self._request(instruction, param)
        if isinstance(given["model"], iModel):
            given["options"] = {**(defaults or {}), **given["options"]}
        shown = given.pop("shown")
        return asked, await chat(self, asked, progression=shown, record=record, **given)

    def _request(
        self, instruction: Instruction | JsonValue, param: ChatParam, *, form: bool = True
    ) -> tuple[Instruction, dict[str, Any]]:
        """What an operation asks, and the model, the options and the messages shown it asks with. The
        instruction holds the form of the answer unless `form` is false."""
        given = param.to_dict()
        _count_shown(given.pop("include_token_usage_to_model", False))
        asks = {
            "shown": given.pop("progression", None),
            "model": given.pop("imodel", None) or self.chat_model,
            "options": given.pop("imodel_kw", None) or {},
        }
        if not form:
            given = {k: v for k, v in given.items() if k not in ("response_format", "structure")}
        if not given.get("images") and given.get("image_detail") == "auto":
            del given["image_detail"]
        # an empty value is nothing the caller gave, and would erase what an Instruction holds
        asked = _instruction_of(instruction, **{k: v for k, v in given.items() if v})
        if not form and asked.content.response_format is not None:
            asked.content = asked.content.with_updates(response_format=None, structure=None)
        return asked, asks

    # --- operations --------------------------------------------------------------------------

    async def communicate(
        self,
        instruction: Instruction | JsonValue = None,
        *,
        guidance: JsonValue = None,
        context: JsonValue = None,
        plain_content: str | None = None,
        sender: SenderRecipient | None = None,
        recipient: SenderRecipient | None = None,
        progression: ID.IDSeq | None = None,
        response_format: type[BaseModel] | BaseModel | None = None,
        request_fields: dict[str, Any] | list[str] | None = None,
        chat_model: Model | None = None,
        parse_model: Model | None = None,
        skip_validation: bool = False,
        images: list[Any] | None = None,
        image_detail: Literal["low", "high", "auto"] | None = None,
        num_parse_retries: int = 3,
        clear_messages: bool = False,
        **kwargs: Any,
    ) -> BaseModel | dict[str, Any] | str | None:
        """Asks the model and records what is said: the answer's text, or what it holds in the form of
        `response_format` or `request_fields`. A model whose answer does not have the form is told what is
        wrong with it and answers again, `num_parse_retries` + 1 times at most. No tool is offered. Any other
        keyword is an option of the request."""
        from lionagi.operations.communicate.communicate import communicate, prepare_communicate_kw

        from ._operation import operation

        async def call() -> Any:
            prepared = prepare_communicate_kw(
                self,
                instruction,
                guidance=guidance,
                context=context,
                plain_content=plain_content,
                sender=sender,
                recipient=recipient,
                progression=progression,
                response_format=response_format,
                request_fields=request_fields,
                chat_model=named(chat_model, made=True),
                parse_model=named(parse_model, made=True),
                skip_validation=skip_validation,
                images=images,
                image_detail=image_detail,
                num_parse_retries=num_parse_retries,
                clear_messages=clear_messages,
                **kwargs,
            )
            return await communicate(self, **prepared)

        asked = plain_content if instruction is None or instruction == "" else instruction
        return await operation(self, "communicate", asked, call)

    async def parse(
        self,
        text: str,
        handle_validation: Literal["raise", "return_value", "return_none"] = "return_value",
        max_retries: int = 3,
        request_type: type[BaseModel] | None = None,
        similarity_algo: str = "jaro_winkler",
        similarity_threshold: float = 0.85,
        fuzzy_match: bool = True,
        handle_unmatched: Literal["ignore", "raise", "remove", "fill", "force"] = "force",
        fill_value: Any = None,
        fill_mapping: dict[str, Any] | None = None,
        strict: bool = False,
        response_format: type[BaseModel] | BaseModel | dict[str, Any] | None = None,
    ) -> BaseModel | dict[str, Any] | str | None:
        """What `text` holds in the form of `response_format`. The model is asked only for a
        text that does not have the form as it is, and up to `max_retries` times again. No message is
        added."""
        from lionagi.operations.parse.parse import parse, prepare_parse_kws

        from ._operation import operation

        prepared = prepare_parse_kws(
            self,
            text,
            handle_validation=handle_validation,
            max_retries=max_retries,
            request_type=request_type,
            similarity_algo=similarity_algo,
            similarity_threshold=similarity_threshold,
            fuzzy_match=fuzzy_match,
            handle_unmatched=handle_unmatched,
            fill_value=fill_value,
            fill_mapping=fill_mapping,
            strict=strict,
            response_format=response_format,
        )
        return await operation(self, "parse", text, lambda: parse(self, **prepared))

    async def interpret(
        self,
        text: str,
        domain: str | None = None,
        style: str | None = None,
        interpret_model: Model | None = None,
        **kwargs: Any,
    ) -> str:
        """A clearer prompt that asks for what `text` does, written by the model. No message is added."""
        from lionagi.operations.interpret.interpret import interpret, prepare_interpret_kw

        from ._operation import operation

        prepared = prepare_interpret_kw(
            self, text, domain, style, interpret_model=named(interpret_model, made=True), **kwargs
        )
        return await operation(self, "interpret", text, lambda: interpret(self, **prepared))

    async def run(
        self,
        instruction: Instruction | JsonValue = "",
        *,
        tools: str | Iterable[str] | bool | None = None,
        max_turns: int | None = None,
        time_budget: float | None = None,
        cost_budget: float | None = None,
        chat_model: Model | None = None,
        guidance: JsonValue = None,
        context: JsonValue = None,
        sender: SenderRecipient | None = None,
        recipient: SenderRecipient | None = None,
        images: list[Any] | None = None,
        image_detail: Literal["low", "high", "auto"] | None = None,
        response_format: type[BaseModel] | BaseModel | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[RoledMessage, None]:
        """Asks the model, and gives each message once the Branch has it: the instruction, then the answer.

        With `tools`, the names of tools the Branch has or True for all of them, the model may call those. It
        has one turn after the other, and the first that calls nothing is its answer. A turn is given as what
        it says, without the calls it makes, and each call as a request and then a response. A call is made
        once the message after its request is asked for. The run raises when it ends without an answer: after
        `max_turns` turns, 100 when left out, after three in a row that gave neither a call nor an answer,
        after `time_budget` seconds, once its turns have cost `cost_budget` as far as the model says what they
        cost, or when the conversation is over the model's `max_input_tokens`, 200,000 when it names none. That
        count is an estimate, so set the model's own limit where it differs. Each turn the model is told what
        it has used of these. `details["reason"]` of the error names the one that ended the run. They are read
        between turns, and a turn under way is not cut short: the model's `timeout` bounds that. A command-line
        agent calls the tools inside one turn, so `max_turns` is refused with one. Without `tools` the model is
        asked once, and none of them is read.

        Calls of tools that only read, as a `Handler` with `effect="read"` says of itself, are made together.
        Any other waits for the calls before it. In a long run the oldest results are taken out of what the
        model is shown, and it has commands to bring one back or to hide more.

        The Branch is held until the last message is given or this is closed, and a call made on it meanwhile
        is part of the run. Closing this ends the run, and what was given stays. Any other keyword is an
        option of the requests.

        A command-line agent's turn counts in its model's `concurrency_limit` until it ends, and lends its place
        to what the program asks that model as it handles a message, on this Branch or another. On Python 3.11 a
        program that reads the messages through `asyncio.wait_for`, or hands them to a task it started before,
        needs a limit of two or more to ask on another Branch.
        """
        from ._run import run

        def asked() -> Instruction:
            return _instruction_of(
                instruction,
                guidance=guidance,
                context=context,
                sender=sender or self.user or "user",
                recipient=recipient or self.id,
                response_format=response_format,
                images=images or None,
                image_detail=image_detail or ("auto" if images else None),
            )

        _refuse_1x("run", kwargs)
        made = run(
            self,
            asked,
            tools=tools,
            model=named(chat_model, made=True),
            options=kwargs,
            max_turns=max_turns,
            time_budget=time_budget,
            cost_budget=cost_budget,
        )
        async with aclosing(made) as messages:
            async for message in messages:
                yield message

    async def act(
        self,
        action_request: ActionRequest | BaseModel | dict[str, Any] | list[Any],
        *,
        strategy: Literal["concurrent", "sequential"] = "concurrent",
        verbose_action: bool = False,
        suppress_errors: bool = True,
        call_params: AlcallParams | None = None,
    ) -> list[ActionResponseModel]:
        """Calls each tool that is asked for, by its `function` and `arguments`, and records the request and the
        result as two messages. A call that is refused or that fails has a result that says so; it is raised
        when `suppress_errors` is false. A program may call any tool of the Branch or of an enabled plugin."""
        from lionagi.operations.act.act import act, prepare_act_kw

        from ._operation import operation
        from ._turns import requested

        prepared = prepare_act_kw(
            self,
            action_request,
            strategy=strategy,
            verbose_action=verbose_action,
            suppress_errors=suppress_errors,
            call_params=call_params,
        )
        asked = requested(action_request)
        return await operation(self, "act", asked, lambda: act(self, **prepared))

    async def operate(
        self,
        *,
        instruct: Instruct | dict[str, Any] | None = None,
        instruction: Instruction | JsonValue = None,
        guidance: JsonValue = None,
        context: JsonValue = None,
        sender: SenderRecipient | None = None,
        recipient: SenderRecipient | None = None,
        progression: ID.IDSeq | None = None,
        chat_model: Model | None = None,
        parse_model: Model | None = None,
        response_format: type[BaseModel] | BaseModel | None = None,
        field_models: list[type[BaseModel]] | None = None,
        reason: bool = False,
        actions: bool = False,
        tools: ToolRef | None = None,
        tool_schemas: list[dict[str, Any]] | None = None,
        invoke_actions: bool = True,
        action_strategy: Literal["sequential", "concurrent"] = "concurrent",
        call_params: AlcallParams | None = None,
        verbose_action: bool = False,
        images: list[Any] | None = None,
        image_detail: Literal["low", "high", "auto"] | None = None,
        skip_validation: bool = False,
        handle_validation: Literal["raise", "return_value", "return_none"] = "return_value",
        clear_messages: bool = False,
        middle: Middle | None = None,
        **kwargs: Any,
    ) -> BaseModel | dict[str, Any] | str | None:
        """Asks the model for an answer in the form of `response_format`. With `actions` it may call tools
        before it answers: it sees what they gave, and goes on until it has answered, for five turns at most.
        The answer is returned with the calls as its `action_requests` and their results as its
        `action_responses`, and all of it is recorded. When nothing is asked for but `actions`, the first turn
        that says something or calls a tool is the last.

        `tools` are the tools the model is offered, every one of the Branch when left out. A call for any
        other is refused, and the refusal is its result. With `invoke_actions=False` no tool is run, and the
        calls are the program's to make. `reason` and the fields of the classes in `field_models` are asked
        for beside the fields of the format. An answer that does not have the form after the last turn is
        returned as its text; `handle_validation` may ask for an error or None in its place. `middle` takes
        the place of the model's turns. Any other keyword is an option of the requests.
        """
        from lionagi.operations.operate.operate import operate, prepare_operate_kw

        from ._operation import operation

        async def call() -> Any:
            _refuse_1x("operate", kwargs)
            prepared = prepare_operate_kw(
                self,
                instruct=instruct,
                instruction=instruction,
                guidance=guidance,
                context=context,
                sender=sender,
                recipient=recipient,
                progression=progression,
                chat_model=named(chat_model, made=True),
                parse_model=named(parse_model, made=True),
                response_format=response_format,
                field_models=field_models,
                reason=reason,
                actions=actions,
                tools=tools,
                tool_schemas=tool_schemas,
                invoke_actions=invoke_actions,
                action_strategy=action_strategy,
                call_params=call_params,
                verbose_action=verbose_action,
                images=images,
                image_detail=image_detail,
                skip_validation=skip_validation,
                handle_validation=handle_validation,
                clear_messages=clear_messages,
                middle=middle,
                **kwargs,
            )
            return await operate(self, **prepared)

        asked = _asked_of({"instruct": instruct, "instruction": instruction})
        return await operation(self, "operate", asked, call)

    async def ReAct(  # noqa: N802
        self,
        instruct: Instruct | dict[str, Any] | None = None,
        instruction: Instruction | JsonValue = None,
        guidance: JsonValue = None,
        context: JsonValue = None,
        interpret: bool = False,
        interpret_domain: str | None = None,
        interpret_style: str | None = None,
        interpret_sample: str | None = None,
        interpret_model: Model | None = None,
        interpret_kwargs: dict[str, Any] | None = None,
        tools: Any = None,
        tool_schemas: Any = None,
        response_format: type[BaseModel] | BaseModel | None = None,
        intermediate_response_options: list[type[BaseModel]] | type[BaseModel] | None = None,
        intermediate_listable: bool = False,
        reasoning_effort: Literal["low", "medium", "high"] | None = None,
        extension_allowed: bool = True,
        max_extensions: int | None = 3,
        response_kwargs: dict[str, Any] | None = None,
        display_as: Literal["json", "yaml"] = "yaml",
        return_analysis: bool = False,
        analysis_model: Model | None = None,
        verbose: bool = False,
        verbose_length: int | None = None,
        continue_after_failed_response: bool = False,
        between_rounds: Callable[[Branch, int], Awaitable[str | None]] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Asks the model to work in rounds: in each it reasons and calls tools, and it says whether it needs
        another, up to `max_extensions`. Then it answers, in the form of `response_format`.

        `tools` are what each round offers, every tool of the Branch when left out. `context` is shown once in
        a request, however many rounds came before. `between_rounds` is called before each further round, and
        a text it returns is what that round is asked. With `return_analysis` what every round said is
        returned, the answer last. Any other keyword is an option of the requests.
        """
        from lionagi.operations.ReAct.ReAct import ReAct_v1

        from ._operation import operation

        given = locals()

        async def call() -> Any:
            return await ReAct_v1(
                self,
                **_rounds(self, "ReAct", given, kwargs),
                return_analysis=return_analysis,
                between_rounds=between_rounds,
            )

        return await operation(self, "ReAct", _asked_of(given), call)

    async def ReActStream(  # noqa: N802
        self,
        instruct: Instruct | dict[str, Any] | None = None,
        instruction: Instruction | JsonValue = None,
        guidance: JsonValue = None,
        context: JsonValue = None,
        interpret: bool = False,
        interpret_domain: str | None = None,
        interpret_style: str | None = None,
        interpret_sample: str | None = None,
        interpret_model: Model | None = None,
        interpret_kwargs: dict[str, Any] | None = None,
        tools: Any = None,
        tool_schemas: Any = None,
        response_format: type[BaseModel] | BaseModel | None = None,
        intermediate_response_options: list[type[BaseModel]] | type[BaseModel] | None = None,
        intermediate_listable: bool = False,
        reasoning_effort: Literal["low", "medium", "high"] | None = None,
        extension_allowed: bool = True,
        max_extensions: int | None = 3,
        response_kwargs: dict[str, Any] | None = None,
        analysis_model: Model | None = None,
        verbose: bool = False,
        display_as: Literal["json", "yaml"] = "yaml",
        verbose_length: int | None = None,
        continue_after_failed_response: bool = False,
        between_rounds: Callable[[Branch, int], Awaitable[str | None]] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[Any, None]:
        """`ReAct`, giving what each round said as it comes, and the answer last. The next round starts when it
        is asked for. The Branch is held until the last is given or this is closed, which ends the loop; a
        call made on the Branch between two rounds is part of the loop, and the next round reads what it
        added."""
        from lionagi.libs.schema.as_readable import as_readable
        from lionagi.operations.ReAct.ReAct import ReActStream

        from ._operation import streamed

        given = locals()

        def make() -> AsyncGenerator[Any, None]:
            prepared = _rounds(self, "ReActStream", given, kwargs)
            return ReActStream(self, **prepared, between_rounds=between_rounds)

        async with aclosing(streamed(self, "ReActStream", _asked_of(given), make)) as said:
            async for item in said:
                if verbose:
                    item, text = item
                    as_readable(f"{text}\n---------\n", md=True, display_str=True)
                yield item


_STORED = "the Branch's store keeps the record of every call"
# what 1.x's operations took and the ones of lionagi 2 do not
_1X_ARGUMENTS = {
    "stream_persist": _STORED,
    "persist_dir": _STORED,
    "snapshot_dir": _STORED,
    "operative": "1.x made its own and did not use the one given; name the form as response_format",
    "exclude_fields": "1.x left no field out for it; name the form as response_format",
    "verbose_analysis": "it is verbose=",
}


def _refuse_1x(where: str, options: dict[str, Any]) -> None:
    """An argument that is gone is said to be, not sent to a provider as an option of the request."""
    _count_shown(options.pop("include_token_usage_to_model", False))
    for name, why in _1X_ARGUMENTS.items():
        if options.pop(name, None):
            raise TypeError(f"{where} takes no {name} in lionagi 2: {why}")


def _rounds(
    branch: Branch, where: str, given: dict[str, Any], options: dict[str, Any]
) -> dict[str, Any]:
    """What both forms of ReAct give the loop, from what they were given."""
    from lionagi.operations.ReAct.ReAct import _merge_instruct, _react_options, prepare_react_kw

    _refuse_1x(where, options)
    if options.pop("verbose_action", False):
        raise TypeError(f"{where} takes no verbose_action: 1.x did not use it")
    given = {
        **given,
        **{name: named(given[name], made=True) for name in ("interpret_model", "analysis_model")},
    }
    merged = _merge_instruct(
        *(given[n] for n in ("instruct", "instruction", "guidance", "context"))
    )
    return prepare_react_kw(
        branch,
        merged,
        instruction_fallback=str(merged),
        **_react_options(given, verbose_analysis=given["verbose"]),
        continue_after_failed_response=given["continue_after_failed_response"],
        imodel_kw=options,
    )


def _asked_of(given: dict[str, Any]) -> Any:
    instruct = given["instruct"]
    if isinstance(instruct, dict):
        return given["instruction"] or instruct.get("instruction")
    return given["instruction"] or getattr(instruct, "instruction", None)


def _count_shown(asked: Any) -> None:
    if asked:
        raise TypeError(
            "include_token_usage_to_model is not in lionagi 2: a count in the request changes it at every "
            "call, so the provider's cache never applies"
        )
