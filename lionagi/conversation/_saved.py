"""A copy of a Branch, and reading what `to_dict` wrote, by this version or by lionagi 1.x (ADR-0158 D8).

Stored data is trusted, but it may hold a password, so what does not fit is refused by the names of its
fields and never with a value.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import ValidationError

from lionagi.protocols.generic import ID, Element

if TYPE_CHECKING:
    from .branch import Branch

__all__ = ("cloned", "made", "stored")

T = TypeVar("T", bound=Element)


def stored(cls: type[Element], data: Mapping[str, Any], class_in_1x: str) -> dict[str, Any]:
    """A copy of `data` under the names the fields have, without the name of the class it was written by when
    that is `cls` or the one 1.x had for it."""
    known = dict(data)
    if "node_metadata" in known:  # its name in a database
        known["metadata"] = known.pop("node_metadata")
    if isinstance(metadata := known.get("metadata"), Mapping):
        known["metadata"] = metadata = dict(metadata)
        if metadata.get("lion_class") in (cls.class_name(full=True), class_in_1x):
            del metadata["lion_class"]
    return known


def made(cls: type[T], known: Mapping[str, Any], *beside: str) -> T:
    """`cls(**known)`, where `known` names only fields and what the class takes `beside` them."""
    problems = [
        "a name with no field"
        for name in known
        if name not in cls.model_fields and name not in beside
    ]
    if not problems:
        try:
            return cls(**known)
        except ValidationError as e:
            # its text repeats what is stored, as a cause would, and as the text of a check written here may
            found = e.errors(include_url=False, include_context=False, include_input=False)
            own = ("value_error", "assertion_error")
            problems = [
                f"{error['loc'][0]}: {'not valid' if error['type'] in own else error['msg']}"
                for error in found
            ]
    raise ValueError(
        f"The stored {cls.__name__.lower()} does not validate ({'; '.join(problems)}). Its values are "
        "left out of this message."
    )


def cloned(branch: Branch, sender: Any = None) -> Branch:
    """A Branch with a copy of the messages, the same tools, models, hooks and context providers, and no run or name
    of the other.

    The copies have ids of their own, so what names a message by its id, in the messages or in the metadata,
    is written again to name the copy.
    """
    from .branch import Branch

    if sender is not None:
        if not ID.is_id(sender):
            raise ValueError(f"Cannot clone Branch: '{sender}' is not a valid sender ID.")
        sender = ID.get_id(sender)
    copies = [message.clone() for message in branch.messages]
    ids = {message.metadata["clone_from"]: str(message.id) for message in copies}
    one = Branch(user=branch.user, messages=copies, metadata={"clone_from": branch})
    one._models = branch._models.copy()
    one._privileges = branch._privileges
    one._shared = branch._shared  # its Session's hooks, also while the copy is in no Session
    one._model_befores = branch._model_befores.copy()
    if (actor := branch._actor) is not None and (actor.befores or actor.afters):
        # what refuses a call on the Branch refuses it on a copy, and a flow runs operations on copies
        one.actor.befores.extend(actor.befores)
        one.actor.afters.extend(actor.afters)
    if branch._context_providers is not None:
        one._context_providers = branch._context_providers.copy()
    if tools := list(branch.tools.values()):
        one.register_tools(tools)

    for message in one.messages:
        message.sender = sender or branch.id
        message.recipient = one.id
        content: Any = message.content
        if (linked := ids.get(str(getattr(content, "action_request_id", None)))) is not None:
            content.action_request_id = linked
        if (linked := ids.get(str(getattr(content, "action_response_id", None)))) is not None:
            content.action_response_id = linked

    if (view := branch.metadata.get("current_progression")) is not None:
        one.metadata["current_progression"] = [
            ID.get_id(ids[str(uid)]) for uid in view if str(uid) in ids
        ]
    return one
