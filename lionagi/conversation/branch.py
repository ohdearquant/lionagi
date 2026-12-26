"""`Branch`, one conversation with a model (ADR-0158).

A Branch keeps the conversation as messages that a caller may read, add to, edit and remove. A chat runs on
the runtime of `lionagi.runtime`, which is loaded when the first one starts.
"""

from __future__ import annotations

import asyncio
import warnings
from collections import deque
from collections.abc import Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Literal, overload

from pydantic import BaseModel, JsonValue, PrivateAttr, field_serializer

from lionagi._deprecation import KEPT_USE_REMOVAL_RELEASE
from lionagi.config import settings
from lionagi.protocols._concepts import Relational
from lionagi.protocols.generic import (
    ID,
    DataLogger,
    DataLoggerConfig,
    Element,
    Log,
    Pile,
    Progression,
)
from lionagi.protocols.messages import (
    AssistantResponse,
    Instruction,
    MessageManager,
    MessageRole,
    RoledMessage,
    SenderRecipient,
    System,
)

from ._models import Models, named
from ._saved import made, stored
from ._slots import Slots

if TYPE_CHECKING:
    from pandas import DataFrame

    from lionagi.hooks.bus import HookBus
    from lionagi.ln.types import Operable
    from lionagi.protocols.action.lion_tool import LionTool
    from lionagi.protocols.action.manager import ActionManager
    from lionagi.protocols.action.tool import FuncTool, Tool
    from lionagi.protocols.context_providers import ContextProviderRegistry, ProviderReport
    from lionagi.protocols.memory import MemoryStore
    from lionagi.runtime.actor import Actor, Backend
    from lionagi.runtime.runstore import RunStore
    from lionagi.session.control import LoopControl, LoopDirective

    from ._budget import TokenBudget
    from ._chat import Held
    from ._models import Model
    from .model import iModel

__all__ = ("Branch",)

_RUNS_KEPT = 4  # earlier runs a chat looks for the beginning of its conversation in
_1X = "lionagi.session.branch.Branch"  # the class a Branch saved by lionagi 1.x names
# what a saved Branch holds beside its fields
_SAVED = ("messages", "logs", "system", "log_config", "chat_model", "parse_model")


class Branch(Element, Relational):
    """One conversation: its messages, the model that answers it and the calls it made.

    `chat_model` is an `iModel`, a `"provider/model"` text, the dict an `iModel` serializes to, or a backend:
    a function from the messages to the model's reply. Left out, it is the model the settings name, and
    `parse_model` is the chat model unless one is given. `tools` are functions, pydantic models or `LionTool`s
    an operation may offer the model; a chat offers none. `store` keeps the record of every chat, and
    `memory` what a program remembers beside the messages, each in memory when none is given.

    The calls on one Branch run one at a time, in the order they were made. Use a Branch each for work that
    is to run at the same time.
    """

    user: SenderRecipient | None = None
    name: str | None = None

    _message_manager: MessageManager = PrivateAttr()
    _log_manager: DataLogger = PrivateAttr()
    _models: Models = PrivateAttr()
    _tools: ActionManager | None = PrivateAttr(None)
    _memory: MemoryStore | None = PrivateAttr(None)
    # what a Session gives its Branches: who hears their events and the bus their hooks are on
    _observer: Any = PrivateAttr(None)
    _hooks: HookBus | None = PrivateAttr(None)
    _owning_session_id: Any = PrivateAttr(None)
    _signal_tasks: set[asyncio.Task[None]] = PrivateAttr(default_factory=set)
    _persist_message_update: Any = PrivateAttr(None)  # set by lionagi.hooks.persist
    _capabilities: Operable | None = PrivateAttr(None)
    _loop_control: LoopControl | None = PrivateAttr(None)
    _context_providers: Any = PrivateAttr(None)
    _last_context_report: ContextVar[Any] = PrivateAttr(
        default_factory=lambda: ContextVar("last_context_report", default=None)
    )
    _last_context_report_fallback: Any = PrivateAttr(None)
    # what a chat runs on: the store of its runs, the actor that has them, made at the first chat, the
    # earlier runs whose entries a later one may replay, and whose turn it is
    _store: RunStore | None = PrivateAttr(None)
    _actor: Actor | None = PrivateAttr(None)
    _earlier: deque[Held] = PrivateAttr(default_factory=lambda: deque(maxlen=_RUNS_KEPT))
    _turns: Slots = PrivateAttr(default_factory=lambda: Slots(1))

    def __init__(
        self,
        *,
        user: SenderRecipient | None = None,
        name: str | None = None,
        messages: Pile[RoledMessage] | None = None,
        system: System | JsonValue = None,
        system_sender: SenderRecipient | None = None,
        chat_model: Model | None = None,
        parse_model: Model | None = None,
        tools: FuncTool | LionTool | list[FuncTool | LionTool] | None = None,
        log_config: DataLoggerConfig | dict[str, Any] | None = None,
        system_datetime: bool | str | None = None,
        system_template: Any = None,
        system_template_context: dict[str, Any] | None = None,
        logs: Pile[Log] | None = None,
        use_lion_system_message: bool = False,
        memory: MemoryStore | None = None,
        store: RunStore | None = None,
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
        self._message_manager = MessageManager(messages=messages)
        self._message_manager._on_message_added.append(self._schedule_emit)
        self._message_manager._on_message_added.append(self._track_message_in_view)
        self._message_manager._on_pile_rewritten.append(self._sync_view_with_pile)
        if system or system_datetime or use_lion_system_message:
            if use_lion_system_message:
                from lionagi.session.prompts import LION_SYSTEM_MESSAGE

                own = f"Developer Prompt: {system}" if system else ""
                system = f"{LION_SYSTEM_MESSAGE}\n\n{own}".strip()
            self._message_manager.add_message(
                system=system,
                system_datetime=system_datetime,
                recipient=self.id,
                sender=system_sender or self.user or MessageRole.SYSTEM,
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
        if store is not None:
            from lionagi.runtime.runstore import RunStore

            if not isinstance(store, RunStore):
                raise TypeError(f"store keeps runs as a RunStore does, and {store!r} is none")
        self._store = store

    @property
    def msgs(self) -> MessageManager:
        return self._message_manager

    @property
    def messages(self) -> Pile[RoledMessage]:
        return self._message_manager.messages

    @property
    def system(self) -> System | None:
        return self._message_manager.system

    @property
    def progression(self) -> Progression:
        """The messages a chat shows its model, in order: all of them, or the part of them kept in
        `metadata["current_progression"]` by a program that folds a long conversation."""
        view = self.metadata.get("current_progression")
        return self._message_manager.progression if view is None else view

    @property
    def logs(self) -> Pile[Log]:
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
    def _action_manager(self) -> ActionManager:
        if self._tools is None:
            from lionagi.protocols.action.manager import ActionManager

            self._tools = ActionManager()
        return self._tools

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
        """The view names only messages the Branch still has, the system message first."""
        view = self.metadata.get("current_progression")
        if view is None:
            return
        view.exclude([uid for uid in view if uid not in self.messages])
        if self.system is not None:
            view.exclude(self.system.id)
            view.insert(0, self.system.id)

    # --- what a Session hears of its Branches -------------------------------------------------

    @property
    def on_message_added(self) -> list[Any]:
        """The functions called with each message as it is added, in order. Add one to be told."""
        return self._message_manager._on_message_added

    async def emit(self, event: Any) -> list[Any]:
        """Tells the Session's observers of `event`. A Branch in no Session tells nobody."""
        return [] if self._observer is None else await self._observer.emit(event)

    async def emit_and_log(self, event: Any) -> list[Any]:
        self._log_manager.log(event)
        return await self.emit(event)

    async def authorize(self, action: Any) -> bool:
        """Whether the Session's gate lets `action` happen. A Branch in no Session has no gate."""
        return True if self._observer is None else await self._observer.authorize(action)

    def _schedule_emit(self, message: Any) -> None:
        """Tells the observers of a new message beside the call that adds it."""
        if self._observer is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        from lionagi.operations._observe import emit_message

        task = loop.create_task(emit_message(self, message))
        self._signal_tasks.add(task)
        task.add_done_callback(self._signal_tasks.discard)

    async def drain_signals(self) -> None:
        """Waits until the observers have heard of every message added before this call."""
        await asyncio.gather(*self._signal_tasks, return_exceptions=True)

    def attach_hook_bus(self, bus: HookBus | None) -> None:
        """Puts the hooks of this Branch's calls on `bus`, or on none."""
        self._hooks = bus

    async def _persist_via_bus(self, message: Any) -> None:
        """What `lionagi.hooks.persist` adds to `on_message_added`."""
        if self._hooks is not None:
            from lionagi.hooks.bus import HookPoint

            await self._hooks.emit(HookPoint.MESSAGE_ADD, branch_id=str(self.id), message=message)

    def control(self, directive: LoopDirective, *, reason: str | None = None) -> None:
        """Leaves a directive for the operation that is running, in the place of an earlier one."""
        from lionagi.session.control import LoopControl

        self._loop_control = LoopControl(directive, reason)

    def poll_control(self) -> LoopControl | None:
        """The directive left last, once."""
        left, self._loop_control = self._loop_control, None
        return left

    @property
    def capabilities(self) -> Operable | None:
        """What the model may emit as structured events."""
        return self._capabilities

    @capabilities.setter
    def capabilities(self, operable: Operable | None) -> None:
        self._capabilities = operable

    def grant_capabilities(self, operable: Operable, *, prompt: bool = True) -> None:
        """Sets the capabilities, and tells the model of them in the system message unless `prompt` is
        false."""
        self._capabilities = operable
        if prompt:
            from lionagi.session.capabilities import (
                CAP_BEGIN,
                CAP_END,
                render_capabilities_prompt,
            )

            block = f"{CAP_BEGIN}\n{render_capabilities_prompt(operable)}\n{CAP_END}"
            own = self._own_system_text().rstrip()
            text = f"{own}\n\n{block}" if own else block
            self.msgs.set_system(self.msgs.create_system(system=text))

    def revoke_capabilities(self) -> None:
        self._capabilities = None
        if self.system is not None:
            text = self._own_system_text() or None
            self.msgs.set_system(self.msgs.create_system(system=text))

    def _own_system_text(self) -> str:
        """The system message without the part that tells of the capabilities."""
        from lionagi.session.capabilities import CAP_BEGIN, CAP_END

        text = (self.system.content.system_message or "") if self.system is not None else ""
        before, begin, rest = text.partition(CAP_BEGIN)
        _, end, after = rest.partition(CAP_END)
        return (before + after).strip() if begin and end else text

    # --- copies -------------------------------------------------------------------------------

    def clone(self, sender: ID.Ref | None = None) -> Branch:
        """A Branch with a copy of the messages and with the same tools and models. The copies are from
        `sender`, or from this Branch, which `metadata["clone_from"]` of the clone is. It has a record of its
        own."""
        from ._clone import cloned

        return cloned(self, sender)

    async def aclone(self, sender: ID.Ref | None = None) -> Branch:
        """`clone`, while no other task changes the messages."""
        async with self.messages:
            return self.clone(sender)

    def to_df(self, *, progression: Progression | None = None) -> DataFrame:
        """The messages as a table: all of them, or those of `progression`."""
        from lionagi.protocols.messages.base import MESSAGE_FIELDS

        order = self.msgs.progression if progression is None else progression
        held = [self.messages[uid] for uid in order if uid in self.messages]
        return Pile(collections=held).to_df(columns=MESSAGE_FIELDS)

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
        data = super().to_dict(mode=mode, db_meta_key=db_meta_key, **kw)
        data["messages"] = (
            self.messages.to_dict(mode=mode)
            if self.messages
            else {"collections": [], "progression": {"order": []}}
        )
        if include_logs and self.logs:
            data["logs"] = self.logs.to_dict(mode=mode)
        if self.system is not None:
            data["system"] = self.system.to_dict(mode=mode)
        if include_log_config:
            data["log_config"] = self._log_manager._config.model_dump()
        return data | self._models.described()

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
            if isinstance(view := metadata.get("current_progression"), Mapping):
                metadata["current_progression"] = Progression.from_dict(dict(view))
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
        progression: Progression | list[ID[RoledMessage].ID] | None = ...,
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
        progression: Progression | list[ID[RoledMessage].ID] | None = ...,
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
        progression: Progression | list[ID[RoledMessage].ID] | None = ...,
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
        progression: Progression | list[ID[RoledMessage].ID] | None = None,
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
        """
        from ._chat import admitted, chat

        if kwargs.pop("include_token_usage_to_model", False):
            raise TypeError(
                "include_token_usage_to_model is not in lionagi 2: a count in the request changes it at "
                "every call, so the provider's cache never applies"
            )
        async with admitted(self):
            asked = self.msgs.create_instruction(
                instruction=instruction,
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
            )
        return (asked, answer) if return_ins_res_message else answer.response

    async def chat_and_record(
        self, instruction: Instruction | JsonValue = None, **kwargs: Any
    ) -> str:
        """`chat`, and then the instruction and the answer are the Branch's next two messages. A chat that
        fails adds none."""
        from ._chat import admitted

        kwargs["return_ins_res_message"] = True
        async with admitted(self):
            asked, answer = await self.chat(instruction, **kwargs)
            await self.msgs.a_add_message(instruction=asked)
            await self.msgs.a_add_message(assistant_response=answer)
        return answer.response
