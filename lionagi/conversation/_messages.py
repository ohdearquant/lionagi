# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The messages of a Branch, in the order they were added."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable, Iterator
from typing import Any, Literal, NoReturn, TypeVar
from uuid import UUID

from lionagi._errors import ItemNotFoundError
from lionagi.protocols.messages import (
    ActionRequest,
    ActionResponse,
    AssistantResponse,
    Instruction,
    RoledMessage,
    System,
)

__all__ = ("Messages",)

_M = TypeVar("_M", bound=RoledMessage)


def _raise_all(errors: list[BaseException]) -> NoReturn:
    if len(errors) == 1:
        raise errors[0]
    raise BaseExceptionGroup("message hooks failed", errors)


def _key(message: RoledMessage | UUID | str) -> UUID:
    """The id of `message`, which may be the message itself or its id as a UUID or a string."""
    if isinstance(message, UUID):
        return message
    if isinstance(message, str):
        return UUID(message)
    if isinstance(message, RoledMessage):
        return message.id
    raise TypeError(f"a message or its id, not {type(message).__name__}")


def _instruction_of(
    instruction: Any = None,
    *,
    context: Any = None,
    handle_context: Literal["extend", "replace"] = "extend",
    guidance: Any = None,
    images: list | None = None,
    plain_content: Any = None,
    image_detail: Literal["low", "high", "auto"] | None = None,
    response_format: Any = None,
    tool_schemas: Any = None,
    structure: Any = None,
    sender: Any = None,
    recipient: Any = None,
) -> Instruction:
    """The Instruction an operation asks: `instruction` itself when it is one, with what else is given
    put into it (context added to its own, unless `handle_context` is "replace"), or else a new one.
    What is None is not given."""
    given = {
        name: value
        for name, value in (
            ("context", context),
            ("guidance", guidance),
            ("images", images),
            ("plain_content", plain_content),
            ("image_detail", image_detail),
            ("response_format", response_format),
            ("tool_schemas", tool_schemas),
            ("structure", structure),
            ("sender", sender),
            ("recipient", recipient),
        )
        if value is not None
    }
    if isinstance(instruction, Instruction):
        if (added := given.pop("context", None)) is not None:
            added = list(added) if isinstance(added, list) else [added]
            own = list(instruction.content.prompt_context) if handle_context == "extend" else []
            given["context"] = own + added
            given["handle_context"] = "replace"
        instruction.update(**given)
        return instruction
    content = {k: v for k, v in given.items() if k not in ("sender", "recipient")}
    content["handle_context"] = handle_context
    if instruction is not None:
        content["instruction"] = instruction
    return Instruction(
        content=content, sender=given.get("sender"), recipient=given.get("recipient")
    )


def _system_of(
    system: Any = None,
    *,
    system_datetime: bool | str | None = None,
    sender: Any = None,
    recipient: Any = None,
) -> System:
    """The system message: `system` itself when it is one, with what else is given put into it, or else a
    new one that holds `system` as its text. What is None is not given."""
    given = {
        name: value
        for name, value in (
            ("system_datetime", system_datetime),
            ("sender", sender),
            ("recipient", recipient),
        )
        if value is not None
    }
    if isinstance(system, System):
        system.update(**given)
        return system
    content: dict[str, Any] = {}
    if system:
        content["system_message"] = system
    if system_datetime is not None:
        content["system_datetime"] = system_datetime
    return System(
        content=content or None, sender=given.get("sender"), recipient=given.get("recipient")
    )


def _message(item: Any) -> RoledMessage:
    """`item`, or the message its dict describes."""
    if isinstance(item, dict):
        from lionagi.protocols.generic.element import Element

        item = Element.from_dict(dict(item))
    if not isinstance(item, RoledMessage):
        raise TypeError(f"a message, not {type(item).__name__}")
    return item


class Messages:
    """The messages of a Branch, each once, in the order they were added, the system message first.

    What it gives back is read only: `messages` and `progression` are tuples, and a message is added,
    replaced or removed only through `add`, `remove`, `set_system` and `clear`. A message
    itself is edited in place, as any object is.
    """

    __slots__ = ("_by_id", "_order", "_system", "_added", "_rewritten", "__weakref__")

    def __init__(self, messages: Iterable[RoledMessage] = (), *, system: System | None = None):
        self._by_id: dict[UUID, RoledMessage] = {}
        self._order: list[UUID] = []
        self._system: System | None = None
        # Called with each message added, and with no argument after messages are removed or the
        # system message is put first, so a holder of some of the ids (a Branch's view) can follow.
        self._added: list[Callable[[RoledMessage], Any]] = []
        self._rewritten: list[Callable[[], Any]] = []
        for message in messages:
            self._put(message)
        if system is not None:
            self._set_system(system)

    # --- the saved form ---------------------------------------------------------------------------

    @classmethod
    def read(cls, value: Any) -> Messages:
        """The messages a Branch is given or was saved with: messages or their dicts in order, or the
        saved form, `{"collections": [...], "progression": {"order": [...]}}`, which lionagi 1.x
        writes and reads too. A system message among them is put first."""
        if value is None:
            return cls()
        if isinstance(value, Messages):
            return cls(value.messages)
        if isinstance(value, dict):
            items = [_message(item) for item in value.get("collections") or ()]
            order = value.get("order")
            if order is None and isinstance(progression := value.get("progression"), dict):
                order = progression.get("order")
            if order is not None:  # an empty order holds no message, as 1.x reads it
                by_id = {m.id: m for m in items}
                ids = [_key(uid) for uid in order]
                if len(set(ids)) != len(ids) or set(ids) != set(by_id):
                    raise ValueError("the saved order does not name the saved messages, each once")
                items = [by_id[uid] for uid in ids]
            return cls(items)
        if isinstance(value, str | bytes) or not isinstance(value, Iterable):
            raise TypeError(f"messages, or their saved form, not {type(value).__name__}")
        return cls([_message(item) for item in value])

    def saved(self, mode: str = "python") -> dict[str, Any]:
        """The saved form `read` takes. lionagi 1.x reads it as a `Pile` of the messages, though it does not
        load a whole Branch that 2.0 saved."""
        return {
            "collections": [m.to_dict(mode=mode) for m in self.messages],
            "progression": {"order": [str(uid) for uid in self._order]},
        }

    # --- reading ----------------------------------------------------------------------------------

    @property
    def messages(self) -> tuple[RoledMessage, ...]:
        by_id = self._by_id
        return tuple(by_id[uid] for uid in self._order)

    @property
    def progression(self) -> tuple[UUID, ...]:
        """The ids of the messages, in their order."""
        return tuple(self._order)

    @property
    def system(self) -> System | None:
        return self._system

    def get(self, message_id: RoledMessage | UUID | str) -> RoledMessage:
        """The message of that id.

        Raises:
            ItemNotFoundError: This holds no message of that id.
            ValueError: A string that is not an id.
            TypeError: Neither a message nor an id.
        """
        uid = _key(message_id)
        try:
            return self._by_id[uid]
        except KeyError:
            raise ItemNotFoundError(f"no message {uid} in this Branch") from None

    def _of_type(self, kind: type[_M]) -> tuple[_M, ...]:
        by_id = self._by_id
        return tuple(m for uid in self._order if type(m := by_id[uid]) is kind)

    def _last_of_type(self, kind: type[_M]) -> _M | None:
        by_id = self._by_id
        for uid in reversed(self._order):
            if type(message := by_id[uid]) is kind:
                return message
        return None

    @property
    def instructions(self) -> tuple[Instruction, ...]:
        return self._of_type(Instruction)

    @property
    def assistant_responses(self) -> tuple[AssistantResponse, ...]:
        return self._of_type(AssistantResponse)

    @property
    def action_requests(self) -> tuple[ActionRequest, ...]:
        return self._of_type(ActionRequest)

    @property
    def action_responses(self) -> tuple[ActionResponse, ...]:
        return self._of_type(ActionResponse)

    @property
    def last_instruction(self) -> Instruction | None:
        return self._last_of_type(Instruction)

    @property
    def last_response(self) -> AssistantResponse | None:
        return self._last_of_type(AssistantResponse)

    def __len__(self) -> int:
        return len(self._order)

    def __bool__(self) -> bool:
        return bool(self._order)

    def __iter__(self) -> Iterator[RoledMessage]:
        return iter(self.messages)

    def __contains__(self, message: object) -> bool:
        """Whether this holds `message`, given as the message or its id."""
        try:
            return _key(message) in self._by_id  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False

    def __repr__(self) -> str:
        return f"Messages({len(self._order)} messages)"

    # --- changing ---------------------------------------------------------------------------------

    def add(self, message: _M) -> _M:
        """Adds `message` after the others, or puts it in the place of the message it has the id of.
        A `System` takes the place of the system message, at the head."""
        if isinstance(message, System):
            self.set_system(message)
            return message
        if not isinstance(message, RoledMessage):
            raise TypeError(f"a message, not {type(message).__name__}")
        self._put(message)
        self._fire_added(message)
        return message

    def set_system(self, system: System) -> None:
        """`system` is the system message, at the head, in the place of the one before it."""
        if not isinstance(system, System):
            raise TypeError(f"a System, not {type(system).__name__}")
        self._set_system(system)
        self._fire_added(system)
        self._fire_rewritten()

    def remove(self, message_id: RoledMessage | UUID | str) -> RoledMessage:
        """Removes the message of that id and gives it back. Links other messages hold to it, such as
        an action request's response id, are left as they are.

        Raises:
            ValueError: It is the system message, which `set_system` replaces.
            ItemNotFoundError: This holds no message of that id.
        """
        message = self.get(message_id)
        if message is self._system:
            raise ValueError("The system message cannot be removed; replace it with set_system.")
        del self._by_id[message.id]
        self._order.remove(message.id)
        self._fire_rewritten()
        return message

    def clear(self) -> None:
        """Removes every message but the system message."""
        system = self._system
        self._by_id.clear()
        self._order.clear()
        if system is not None:
            self._by_id[system.id] = system
            self._order.append(system.id)
        self._fire_rewritten()

    def _replace(self, messages: Iterable[RoledMessage]) -> None:
        """Holds `messages` alone, in their order, in the place of every message it held. A `System`
        among them is the system message; with none, the system message before stays."""
        given = list(messages)
        system = next((m for m in given if isinstance(m, System)), self._system)
        self._by_id.clear()
        self._order.clear()
        self._system = None
        for message in given:
            self._put(message)
        if system is not None:
            self._set_system(system)
        self._fire_rewritten()

    # --- inside -----------------------------------------------------------------------------------

    def _put(self, message: RoledMessage) -> None:
        if isinstance(message, System):
            self._set_system(message)
            return
        if message.id not in self._by_id:
            self._order.append(message.id)
        self._by_id[message.id] = message

    def _set_system(self, system: System) -> None:
        old = self._system
        if old is not None and old.id != system.id:
            self._by_id.pop(old.id, None)
            self._order.remove(old.id)
        if system.id in self._by_id:
            self._order.remove(system.id)
        self._by_id[system.id] = system
        self._order.insert(0, system.id)
        self._system = system

    def _fire_added(self, message: RoledMessage) -> None:
        errors: list[BaseException] = []
        for hook in list(self._added):
            try:
                _not_awaited(hook, hook(message))
            except BaseException as exc:  # noqa: BLE001  every hook runs, then all errors are raised
                errors.append(exc)
        if errors:
            _raise_all(errors)

    def _fire_rewritten(self) -> None:
        for hook in list(self._rewritten):
            _not_awaited(hook, hook())


def _not_awaited(hook: Callable[..., Any], result: Any) -> None:
    """A hook is called and never awaited, so one that gives back an awaitable is refused, and the
    coroutine it made is closed rather than left to warn that it was never awaited."""
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError(
            f"a message hook is called and not awaited, so it cannot be async: {hook!r}"
        )
