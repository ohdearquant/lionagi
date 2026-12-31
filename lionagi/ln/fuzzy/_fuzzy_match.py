from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Literal

from ..types import KeysLike, Params, Unset
from ._string_similarity import (
    SIMILARITY_ALGO_MAP,
    SIMILARITY_TYPE,
    SimilarityFunc,
    string_similarity,
)

__all__ = (
    "fuzzy_match_keys",
    "FuzzyMatchKeysParams",
)


HandleUnmatched = Literal["ignore", "raise", "remove", "fill", "force"]


def fuzzy_match_keys(
    d_: dict[str, Any],
    keys: KeysLike,
    /,
    *,
    similarity_algo: SIMILARITY_TYPE | SimilarityFunc = "jaro_winkler",
    similarity_threshold: float = 0.85,
    fuzzy_match: bool = True,
    handle_unmatched: HandleUnmatched = "ignore",
    fill_value: Any = None,
    fill_mapping: dict[str, Any] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Remap dict keys to expected keys via exact + fuzzy matching; handle_unmatched controls missing/extra key policy."""
    if not isinstance(d_, dict):
        raise TypeError("First argument must be a dictionary")
    if keys is None:
        raise TypeError("Keys argument cannot be None")
    # A bare str is a Sequence[str] but iterates as characters, not key names — reject early.
    if isinstance(keys, str):
        raise TypeError(
            "keys must be a Mapping (dict) or a non-string Sequence of key names "
            "(e.g. list, tuple, frozenset); got a bare str"
        )
    if not 0.0 <= similarity_threshold <= 1.0:
        raise ValueError("similarity_threshold must be between 0.0 and 1.0")

    # Mapping types expose expected keys via .keys(); other Sequence types are iterable directly.
    # The order of a set of strings changes from one process to the next, and it would decide which of two close
    # keys takes a field. So keys given as a set are sorted, and any others keep their order.
    if isinstance(keys, set | frozenset):
        # by what the string is: a subclass may print two different ones the same
        keys = sorted(keys, key=lambda k: str.__str__(k) if isinstance(k, str) else str(k))
    expected = dict.fromkeys(keys)
    if not expected:
        return d_.copy()

    corrected_out = {}
    matched_expected = set()
    matched_input = set()

    if isinstance(similarity_algo, str):
        if similarity_algo not in SIMILARITY_ALGO_MAP:
            raise ValueError(f"Unknown similarity algorithm: {similarity_algo}")
        similarity_func = SIMILARITY_ALGO_MAP[similarity_algo]
    else:
        similarity_func = similarity_algo

    # First pass: exact matches
    for key in d_:
        if key in expected:
            corrected_out[key] = d_[key]
            matched_expected.add(key)
            matched_input.add(key)

    # Second pass: fuzzy matching if enabled
    if fuzzy_match:
        remaining_input = [key for key in d_ if key not in matched_input]
        remaining_expected = [key for key in expected if key not in matched_expected]

        for key in remaining_input:
            if not remaining_expected:
                break

            matches = string_similarity(
                key,
                remaining_expected,
                algorithm=similarity_func,
                threshold=similarity_threshold,
                return_most_similar=True,
            )

            if matches:
                match = matches
                corrected_out[match] = d_[key]
                matched_expected.add(match)
                matched_input.add(key)
                remaining_expected.remove(match)
            elif handle_unmatched == "ignore":
                corrected_out[key] = d_[key]

    unmatched_input = [key for key in d_ if key not in matched_input]
    unmatched_expected = [key for key in expected if key not in matched_expected]

    if handle_unmatched == "raise" and unmatched_input:
        raise ValueError(f"Unmatched keys found: {unmatched_input}")

    elif handle_unmatched == "ignore":
        for key in unmatched_input:
            corrected_out[key] = d_[key]

    elif handle_unmatched in ("fill", "force"):
        for key in unmatched_expected:
            if fill_mapping and key in fill_mapping:
                corrected_out[key] = fill_mapping[key]
            else:
                corrected_out[key] = fill_value

        # For "fill" mode, also keep unmatched original keys
        if handle_unmatched == "fill":
            for key in unmatched_input:
                corrected_out[key] = d_[key]

    if strict and unmatched_expected:
        raise ValueError(f"Missing required keys: {unmatched_expected}")

    return corrected_out


@dataclass(slots=True, init=False, frozen=True, eq=False)
class FuzzyMatchKeysParams(Params):
    _func: ClassVar[Any] = fuzzy_match_keys

    similarity_algo: SIMILARITY_TYPE | SimilarityFunc = "jaro_winkler"
    similarity_threshold: float = 0.85

    fuzzy_match: bool = True
    handle_unmatched: HandleUnmatched = "ignore"

    fill_value: Any = Unset
    fill_mapping: dict[str, Any] | Any = Unset
    strict: bool = False

    def __call__(self, d_: dict[str, Any], keys: KeysLike) -> dict[str, Any]:
        return fuzzy_match_keys(d_, keys, **self.default_kw())
