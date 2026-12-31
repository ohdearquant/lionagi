# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The keys of a reply, matched to the fields of a form."""

from typing import Any

from lionagi.ln import fuzzy_validate_mapping, is_pydantic_model_class
from lionagi.ln.fuzzy import FuzzyMatchKeysParams
from lionagi.ln.types import Undefined

__all__ = ("read_fields",)


def read_fields(
    reply: Any, response_format: Any, params: FuzzyMatchKeysParams | dict | bool | None
) -> Any:
    """`reply` under the names of the fields its keys are close to, as `params` say. Without `params` it stays as
    it is."""
    if isinstance(params, dict):
        params = FuzzyMatchKeysParams(**params)
    if isinstance(params, FuzzyMatchKeysParams):
        return _by_field(reply, response_format, params.to_dict())
    return _by_field(reply, response_format, {"handle_unmatched": "force"}) if params else reply


def _by_field(reply: Any, response_format: Any, params: dict[str, Any]) -> dict[str, Any]:
    """The reply under the names of the fields it is matched to.

    A field that a reply leaves out keeps the default its model declares. It is given `fill_value` when it
    has no default, when a value to fill with was named, and when the reply has none of the fields.
    """
    keys = response_format.model_fields if isinstance(response_format, type) else response_format
    if not is_pydantic_model_class(response_format) or params.get("fill_value") is not None:
        return fuzzy_validate_mapping(reply, keys, **params)
    found = fuzzy_validate_mapping(reply, keys, **{**params, "fill_value": Undefined})
    left_out = [name for name, value in found.items() if value is Undefined]
    for name in left_out:
        if keys[name].is_required() or len(left_out) == len(keys):
            found[name] = None
        else:
            del found[name]
    return found
