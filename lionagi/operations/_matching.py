# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The JSON of a text, read into a form."""

import re
from typing import Any

from pydantic import ValidationError

from lionagi.ln import extract_json, fuzzy_validate_mapping, is_pydantic_model_class, to_list
from lionagi.ln.fuzzy import FuzzyMatchKeysParams
from lionagi.ln.types import Undefined

from .types import ExtractionError, ParseError, SchemaRejectedError

__all__ = ("in_form", "matching", "read_fields")

_BETWEEN = re.compile(r"[\W_]+")  # what separates the words of a key


def matching(
    *, similarity_algo: Any = None, similarity_threshold: float | None = None, **settings: Any
) -> FuzzyMatchKeysParams:
    """How the keys of an answer are matched to the fields of its form. A key is a field's when the two differ in
    case and separators only: `is_invalid` is very like `is_valid` and says the opposite, and a model that wrote
    another key is asked again. A program that names an algorithm or a threshold has keys matched by likeness."""
    if similarity_algo is None and similarity_threshold is None:
        return FuzzyMatchKeysParams(similarity_algo=_same_words, **settings)
    return FuzzyMatchKeysParams(
        similarity_algo=similarity_algo or "jaro_winkler",
        similarity_threshold=0.85 if similarity_threshold is None else similarity_threshold,
        **settings,
    )


def _same_words(one: str, other: str) -> float:
    one, other = (_BETWEEN.sub("", key).casefold() for key in (one, other))
    return float(one == other != "")


def in_form(text: str, form: Any, params: FuzzyMatchKeysParams | dict | None = None) -> Any:
    """What `text` holds, as an instance of the class `form` or, with keys for a form, as a dict. A `ParseError` says
    why it holds none."""
    try:
        found = extract_json(text, fuzzy_parse=True, return_one_if_single=False)
        found = to_list(found, flatten=True)[0] if found else None
        found = read_fields(found, form, params)
        if not is_pydantic_model_class(form):
            return found
        try:
            return form.model_validate(found)
        except ValidationError as e:  # there was JSON, and the class refuses what it says
            raise SchemaRejectedError(f"Failed to parse text: {e}", validation_error=e) from e
    except ParseError:
        raise
    except Exception as e:
        raise ExtractionError(f"Failed to parse text: {e}") from e


def read_fields(
    reply: Any, response_format: Any, params: FuzzyMatchKeysParams | dict | bool | None
) -> Any:
    """`reply` under the names of the fields its keys are matched to, as `params` say. Without `params` it stays as
    it is."""
    if isinstance(params, dict):
        params = matching(**params)
    elif params and not isinstance(params, FuzzyMatchKeysParams):
        params = matching(handle_unmatched="force")
    return _by_field(reply, response_format, params.to_dict()) if params else reply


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
