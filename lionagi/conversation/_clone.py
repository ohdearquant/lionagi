"""A copy of a Branch that goes on by itself (ADR-0158 D8)."""

from __future__ import annotations

from typing import Any

from lionagi.ln import copy
from lionagi.protocols.generic import ID, Progression

from .branch import Branch

__all__ = ("cloned",)

# what a program that folds a long conversation keeps in a Branch's metadata about its messages, by their
# ids: lists of them, and things kept for each
_LISTS = ("context_delivered", "context_restored_results")
_KEPT_FOR = ("context_read_results", "context_fold_calls")


def cloned(branch: Branch, sender: Any = None) -> Branch:
    """A Branch with a copy of the messages, the same tools, models and hooks, and no run, log or name of the other.

    The copies have ids of their own, so what names a message by its id, in the messages or in the metadata,
    is written again to name the copy.
    """
    if sender is not None:
        if not ID.is_id(sender):
            raise ValueError(f"Cannot clone Branch: '{sender}' is not a valid sender ID.")
        sender = ID.get_id(sender)
    copies = [message.clone() for message in branch.messages]
    ids = {message.metadata["clone_from"]: str(message.id) for message in copies}
    made = Branch(user=branch.user, messages=copies, metadata={"clone_from": branch})
    made._models = branch._models.copy()
    made._privileges = branch._privileges
    made._shared = branch._shared  # its Session's hooks, also while the copy is in no Session
    made._model_befores = branch._model_befores.copy()
    if (actor := branch._actor) is not None and (actor.befores or actor.afters):
        # what refuses a call on the Branch refuses it on a copy, and a flow runs operations on copies
        made.actor.befores.extend(actor.befores)
        made.actor.afters.extend(actor.afters)
    if tools := list(branch.tools.values()):
        made.register_tools(tools)

    for message in made.messages:
        message.sender = sender or branch.id
        message.recipient = made.id
        clipped = str(message.metadata.get("clipped_from"))
        if clipped in ids:
            message.metadata["clipped_from"] = ids[clipped]
        content: Any = message.content
        if (linked := ids.get(str(getattr(content, "action_request_id", None)))) is not None:
            content.action_request_id = linked
        if (linked := ids.get(str(getattr(content, "action_response_id", None)))) is not None:
            content.action_response_id = linked

    held = branch.metadata
    for key in _LISTS:
        if key in held:
            made.metadata[key] = [ids[str(uid)] for uid in held[key] if str(uid) in ids]
    for key in _KEPT_FOR:
        if key in held:
            made.metadata[key] = {
                ids[str(uid)]: copy(kept, deep=True)
                for uid, kept in held[key].items()
                if str(uid) in ids
            }
    if (view := held.get("current_progression")) is not None:
        made.metadata["current_progression"] = Progression(
            order=[ids[str(uid)] for uid in view if str(uid) in ids]
        )
    return made
