"""The models of a Branch, by the role each plays."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, TypeAlias

if TYPE_CHECKING:
    from lionagi.runtime.actor import Backend

    from .model import iModel

    Model: TypeAlias = iModel | Backend | str | Mapping[str, Any]

__all__ = ("Models", "named")


_MAKING = threading.Lock()  # clones may run on different threads, and each asks for the one model


class _Later:
    """A model given as data, or the one the settings name where `data` is None. It is made when it is first asked
    for, once for a Branch and the clones of it, so that they share its `concurrency_limit`."""

    __slots__ = ("_model", "data")

    def __init__(self, data: Mapping[str, Any] | None) -> None:
        self.data, self._model = data, None

    def made(self, role: str) -> iModel:
        from .model import iModel

        with _MAKING:
            if self._model is None:
                if self.data is not None and set(self.data) == {"backend"}:
                    raise ValueError(
                        f"this Branch was saved with {self.data['backend']} as its {role} model, a backend, "
                        f"which is not saved with it: give it as {role}_model"
                    )
                self._model = iModel() if self.data is None else iModel.from_dict(self.data)
            return self._model


class Models:
    """`chat` answers. `parse` repairs a structured answer, and is the chat model unless one was given. A
    program may keep others beside them under names of its own.

    A model given as data, and the one the settings name, is made when it is first asked for, so a Branch
    that is only read makes none.
    """

    __slots__ = ("_held",)

    def __init__(self, chat: Model | None = None, parse: Model | None = None) -> None:
        self._held: dict[str, Any] = {}
        self.register_imodel("chat", chat)
        self.register_imodel("parse", parse)

    @property
    def chat(self) -> iModel | Backend:
        return self._made("chat")

    @property
    def parse(self) -> iModel | Backend:
        return self._made("chat" if self._held["parse"] is None else "parse")

    def register_imodel(self, name: str, model: Model | None) -> None:
        held = named(model)
        if isinstance(held, Mapping) or (held is None and name == "chat"):
            held = _Later(held)
        self._held[name] = held

    def copy(self) -> Models:
        """The models of a clone, which are the same ones."""
        made = Models.__new__(Models)
        made._held = self._held.copy()
        return made

    def described(self) -> dict[str, dict[str, Any]]:
        """What a Branch writes of them: the chat model, and the parse model when it is another one."""
        chat, parse = self._held["chat"], self._held["parse"]
        written = {"chat_model": _description(chat)}
        if parse is not None and parse is not chat:
            written["parse_model"] = _description(parse)
        return written

    def _made(self, role: str) -> Any:
        held = self._held[role]
        return held.made(role) if isinstance(held, _Later) else held


def named(value: Any, *, made: bool = False) -> Any:
    """A model as a Branch keeps it. A name is resolved now, so a wrong one fails here. A dict waits until
    the model is used unless it is to be `made` now."""
    if value is None or value == "" or value == {}:
        return None
    if isinstance(value, str):
        from .model import iModel

        return iModel(model=value)
    if isinstance(value, Mapping):
        if not made:
            return value
        from .model import iModel

        return iModel.from_dict(value)
    if not isinstance(value, Callable) and not hasattr(value, "backend"):
        raise TypeError(
            f"a model is an iModel, its name, the dict it serializes to or a backend, not {value!r}"
        )
    return value


def _description(model: Any) -> dict[str, Any]:
    if isinstance(model, _Later):
        if model._model is None and model.data is not None:
            return dict(model.data)
        model = model.made("chat")
    if hasattr(model, "backend"):
        return model.to_dict()
    kind = model if hasattr(model, "__qualname__") else type(model)
    return {"backend": f"{kind.__module__}.{kind.__qualname__}"}
