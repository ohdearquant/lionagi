"""Reading what `to_dict` wrote, by this version or by lionagi 1.x (ADR-0158 D8).

Stored data is trusted, but it may hold a password, so what does not fit is refused by the names of its
fields and never with a value.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from pydantic import ValidationError

from lionagi.protocols.generic import Element

__all__ = ("made", "stored")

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
