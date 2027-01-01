# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What an operation of 1.x took and one of lionagi 2 does not. It is refused by its name, and not sent to a provider
as an option of the request."""

from __future__ import annotations

from typing import Any

__all__ = ("refuse_form", "refuse_removed")

_STORED = "the Branch's store keeps the record of every call"
_FORM = "name the form as response_format"
_CLEARER = "ask for a clearer prompt with `chat`, and give that as the instruction"
_REMOVED = {
    "request_model": _FORM,
    "operative_model": _FORM,
    "operative": f"1.x made its own and did not use the one given; {_FORM}",
    "exclude_fields": f"1.x left no field out for it; {_FORM}",
    "imodel": "it is chat_model=",
    "stream_persist": _STORED,
    "persist_dir": _STORED,
    "snapshot_dir": _STORED,
    "include_token_usage_to_model": (
        "a count in the request changes it at every call, so the provider's cache never applies"
    ),
    "verbose_analysis": "it is verbose=",
    "instruct": "give what is in it as instruction=, guidance= and context=",
    "middle": "call a function of your own that takes the Branch",
    **dict.fromkeys(
        (
            "interpret",
            "interpret_domain",
            "interpret_style",
            "interpret_sample",
            "interpret_model",
            "interpret_kwargs",
        ),
        _CLEARER,
    ),
}


def refuse_removed(where: str, options: dict[str, Any], **more: str) -> None:
    """Raises for an argument in `options` that is gone. One that asks for nothing, such as a None, is taken out.
    `more` are others that `where` does not take, each with the reason."""
    for name, why in (_REMOVED | more).items():
        if options.pop(name, None):
            raise TypeError(f"{where}() no longer accepts {name!r}: {why}")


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
    if read and isinstance(form, dict) and _is_schema(form):
        raise TypeError(
            "response_format is a JSON schema, and a dict names the keys of the answer. Give a pydantic class, or "
            "a dict such as {'title': 'the title of the page'}"
        )
