# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The JSON of a text, read into a form."""

import re
from collections.abc import Iterable
from typing import Any

from pydantic import ValidationError

from lionagi.ln import extract_json, fuzzy_validate_mapping, is_pydantic_model_class, to_list
from lionagi.ln.fuzzy import FuzzyMatchKeysParams, string_similarity
from lionagi.ln.types import Undefined

from .types import ExtractionError, ParseError, SchemaRejectedError

__all__ = ("in_form", "matching", "read_fields")

_BETWEEN = re.compile(r"[\s_-]+")  # what separates the words of a key
_ALIKE = 0.85  # from here on a key may be a field's name misspelled, or say the opposite of it


def matching(
    *, similarity_algo: Any = None, similarity_threshold: float | None = None, **settings: Any
) -> FuzzyMatchKeysParams:
    """How the keys of an answer are matched to the fields of its form. A key is a field's when the two differ in
    case and separators only: `is_invalid` is very like `is_valid` and says the opposite, and a model that wrote
    it in place of the field is asked again. A program that names an algorithm or a threshold has keys matched by
    likeness."""
    if similarity_algo is None and similarity_threshold is None:
        return FuzzyMatchKeysParams(similarity_algo=_same_words, **settings)
    return FuzzyMatchKeysParams(
        similarity_algo=similarity_algo or "jaro_winkler",
        similarity_threshold=0.85 if similarity_threshold is None else similarity_threshold,
        **settings,
    )


def _words(key: str) -> str:
    # A letter at a time: `lower` of a whole word has two forms of `Σ`, and `casefold` reads `ß` as `ss`
    return "".join(map(_small, _BETWEEN.sub("", key))) or key


def _small(letter: str) -> str:
    # by way of its capital, which `ı` shares with `i`
    return folded if len(folded := letter.upper().casefold()) == 1 else letter.lower()


def _same_words(one: str, other: str) -> float:
    return float(_words(one) == _words(other))


def _check_alike(reply: Any, keys: Iterable[str]) -> None:
    """Raises for a key that is no field's and very like one that the reply leaves out. The value would be lost
    without a word where that field has a default."""
    if not isinstance(reply, dict):
        return
    fields = {_words(name): name for name in keys}
    said = {_words(key): key for key in reply if isinstance(key, str)}
    if not (left_out := [word for word in fields if word not in said]):
        return
    for word in (word for word in said if word not in fields):
        if alike := string_similarity(word, left_out, threshold=_ALIKE, return_most_similar=True):
            key, name = said[word], fields[alike]
            raise SchemaRejectedError(
                f"{key!r} is the name of no field, and there is no {name!r}. Write {name!r} if that is what it"
                f" is, and leave {key!r} out if it is not"
            )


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
    if not params:
        return reply
    if (
        params.similarity_algo is _same_words
        and params.fuzzy_match
        and not _takes_any(response_format)
    ):
        _check_alike(reply, _keys(response_format))
    return _by_field(reply, response_format, params.to_dict())


def _keys(response_format: Any) -> Any:
    return response_format.model_fields if isinstance(response_format, type) else response_format


def _takes_any(response_format: Any) -> bool:
    """Whether the class keeps the keys it does not name, so that none is lost."""
    return is_pydantic_model_class(response_format) and (
        response_format.model_config.get("extra") == "allow"
    )


def _by_field(reply: Any, response_format: Any, params: dict[str, Any]) -> dict[str, Any]:
    """The reply under the names of the fields it is matched to.

    A field that a reply leaves out keeps the default its model declares. It is given `fill_value` when it
    has no default, when a value to fill with was named, and when the reply has none of the fields.
    """
    keys = _keys(response_format)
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
