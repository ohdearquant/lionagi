"""The models of a Branch, by the role each plays."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, TypeAlias

if TYPE_CHECKING:
    from lionagi.runtime.actor import Backend

    from .model import iModel

    Model: TypeAlias = iModel | Backend | str | Mapping[str, Any]

__all__ = ("Models", "named")


class Models:
    """`chat` answers. `parse` repairs a structured answer, and is the chat model unless one was given. A
    program may keep others beside them under names of its own.

    A model given as data, and the one the settings name, is made when it is first asked for, so a Branch
    that is only read makes none.
    """

    __slots__ = ("_held",)

    def __init__(self, chat: Model | None = None, parse: Model | None = None) -> None:
        self._held: dict[str, Any] = {"chat": named(chat), "parse": named(parse)}

    @property
    def chat(self) -> iModel | Backend:
        return self._made("chat")

    @property
    def parse(self) -> iModel | Backend:
        return self._made("chat" if self._held["parse"] is None else "parse")

    @property
    def registry(self) -> dict[str, Any]:
        """Every model by its name, each of them made."""
        return {role: self.parse if role == "parse" else self._made(role) for role in self._held}

    def register_imodel(self, name: str, model: Model | None) -> None:
        self._held[name] = named(model)

    async def shutdown(self, *, per_model_timeout: float = 10.0) -> None:
        """Nothing is held open between calls, so there is nothing to close."""

    def copy(self) -> Models:
        """The models of a clone. A command-line agent is copied, so the clone's calls count against a limit
        of their own, and any other model is shared. One model in two roles stays one."""
        made, copies = Models(), {}
        for role, model in self._held.items():
            if getattr(model, "is_cli", False) is True:
                if id(model) not in copies:
                    copies[id(model)] = model.copy()
                model = copies[id(model)]
            made._held[role] = model
        return made

    def described(self) -> dict[str, dict[str, Any]]:
        """What a Branch writes of them: the chat model, and the parse model when it is another one."""
        chat, parse = self._held["chat"] or self.chat, self._held["parse"]
        written = {"chat_model": _description(chat)}
        if parse is not None and parse is not chat:
            written["parse_model"] = _description(parse)
        return written

    def _made(self, role: str) -> Any:
        held = self._held[role]
        if held is None or isinstance(held, Mapping):
            from .model import iModel

            if held is not None and set(held) == {"backend"}:
                raise ValueError(
                    f"this Branch was saved with {held['backend']} as its {role} model, a backend, which is "
                    f"not saved with it: give it as {role}_model"
                )
            held = self._held[role] = iModel() if held is None else iModel.from_dict(held)
        return held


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
    if isinstance(model, Mapping):
        return dict(model)
    if hasattr(model, "backend"):
        return model.to_dict()
    kind = model if hasattr(model, "__qualname__") else type(model)
    return {"backend": f"{kind.__module__}.{kind.__qualname__}"}
