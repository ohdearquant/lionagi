# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A `response_format` that is none."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from lionagi.ln import is_pydantic_model_class

__all__ = ("refuse_form",)

# what a JSON schema of an object or a list says beside its `type`, never as a text
_KEYWORDS = (
    *("properties", "required", "additionalProperties", "patternProperties", "propertyNames"),
    *("minProperties", "maxProperties", "items", "prefixItems", "minItems", "maxItems"),
)


def _is_schema(form: dict[Any, Any]) -> bool:
    if not form.keys().isdisjoint(("$schema", "$ref", "$defs")):
        return True
    kind = form.get("type")
    if kind == "json_schema":  # as the provider's own argument has it, of either of its two APIs
        return "json_schema" in form or isinstance(form.get("schema"), dict)
    if isinstance(kind, list):  # one that may be null
        kind = next((one for one in kind if one in ("object", "array")), "")
    if kind in ("object", "array", "json_object") and len(form) == 1:
        return True
    if any(isinstance(form.get(word), list) for word in ("allOf", "anyOf", "oneOf")):
        return True
    if kind is None:  # the type may be left out
        return isinstance(form.get("properties"), dict) and isinstance(form.get("required"), list)
    return kind in ("object", "array") and any(
        not isinstance(form.get(word, ""), str) for word in _KEYWORDS
    )


def refuse_form(form: object, *, read: bool = True) -> None:
    """Raises for a `response_format` that is no form. An `Operable` is the commands of an actor: 1.x took one of its own
    and gave back the text. The keys of a dict are those of the answer, so one that is a JSON schema asks for an answer
    with a `type` and `properties`, which is wrong when somebody will `read` it."""
    from lionagi.runtime import Operable

    if isinstance(form, Operable):
        raise TypeError(
            "response_format takes a pydantic class or a dict, and an Operable is the commands of an actor"
        )
    if not (
        form is None
        or isinstance(form, (BaseModel, Mapping))
        or is_pydantic_model_class(form)
        or (
            isinstance(form, (list, tuple, set, frozenset))
            and all(isinstance(k, str) for k in form)
        )
    ):
        raise TypeError(
            f"response_format takes a pydantic class, or a dict or a list with the keys of the answer, got {form!r}. "
            "Give a class that has the type, such as `class Answer(BaseModel): value: list[int]`"
        )
    if read and isinstance(form, dict) and _is_schema(form):
        raise TypeError(
            "response_format is a JSON schema, and a dict names the keys of the answer. Give a pydantic class, or "
            "a dict such as {'title': 'the title of the page'}"
        )
