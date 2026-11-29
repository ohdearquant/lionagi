# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Model names for the Antigravity CLI, resolved without accessing a provider or account.

What agy serves is data, in this package's models.yaml under ``gemini_code``: each
Gemini family with the tiers agy serves for it, the display names that take no tier, the
short names, their other spellings, and the model a request that names none runs. A name
none of it lists is passed to agy as written, and agy says whether it serves it.
"""

from __future__ import annotations

import logging
import re

from lionhub.providers._model_data import provider_models
from lionhub.providers.model_spec import _GEMINI_EFFORT_TIERS, _gemini_tier

__all__ = ("resolve_agy_model",)

log = logging.getLogger("antigravity-cli")

_AGY_DATA = provider_models("lionhub.providers.google", "gemini_code")
_DEFAULT_MODEL: str = _AGY_DATA.string("default_model")


def _agy_families() -> dict[str, tuple[str, ...]]:
    families = _AGY_DATA.section("families", required=True)
    table = {family: families.strings(family, required=True) for family in families.keys()}
    for family, tiers in table.items():
        if not tiers:
            raise families.invalid(family, "expected at least one tier")
    return table


# Each Gemini family, by its display name without the tier, and the tiers agy serves for it.
_FAMILY_TIERS: dict[str, tuple[str, ...]] = _agy_families()

# Every display name agy serves: each family at each of its tiers, and the untiered names.
_AGY_MODELS: frozenset[str] = frozenset(
    {f"{family} ({tier})" for family, tiers in _FAMILY_TIERS.items() for tier in tiers}
    | set(_AGY_DATA.strings("untiered_models"))
)


def _family_and_tier(name: str) -> tuple[str, str] | None:
    """``name``'s family and tier when it is a display name with a tier, else None."""
    family, sep, rest = name.rpartition(" (")
    if not sep or not rest.endswith(")"):
        return None
    tier = rest[:-1]
    if tier not in _FAMILY_TIERS.get(family, ()):
        return None
    return family, tier


def _agy_aliases() -> dict[str, str]:
    """Each short name, lowercased, to the display name it stands for."""
    aliases: dict[str, str] = {}
    for name, target in _AGY_DATA.string_map("aliases").items():
        if target not in _AGY_MODELS:
            raise _AGY_DATA.invalid(
                f"aliases.{name}", f"{target!r} is not a display name this file lists"
            )
        key = name.strip().lower()
        if aliases.get(key, target) != target:
            raise _AGY_DATA.invalid(
                "aliases", f"{key!r} stands for both {aliases[key]!r} and {target!r}"
            )
        aliases[key] = target
    return aliases


# Short names, matched lowercased and without surrounding spaces.
_MODEL_ALIASES: dict[str, str] = _agy_aliases()


def _agy_spellings() -> dict[str, str]:
    """Each other spelling of a short name to that short name."""
    spellings = _AGY_DATA.string_map("spellings")
    for spelling, name in spellings.items():
        if name not in _MODEL_ALIASES:
            raise _AGY_DATA.invalid(
                f"spellings.{spelling}", f"{name!r} is not a short name this file lists"
            )
    return spellings


_AGY_SPELLINGS: dict[str, str] = _agy_spellings()


def _qualified_alias() -> re.Pattern[str]:
    """A short name or spelling, then an optional release qualifier, then an optional tier."""
    qualifiers = _AGY_DATA.strings("qualifiers")
    tiers = _AGY_DATA.strings("tier_suffixes")
    for tier in tiers:
        if tier not in _GEMINI_EFFORT_TIERS:
            raise _AGY_DATA.invalid(
                "tier_suffixes", f"{tier!r} is not an effort level effort_tiers lists"
            )
    qualifier = "|".join(re.escape(word) for word in qualifiers) or "(?!)"
    tier = "|".join(re.escape(word) for word in tiers) or "(?!)"
    return re.compile(rf"(.+?)(?:-(?:{qualifier}))?(?:-({tier}))?")


_AGY_QUALIFIED_ALIAS: re.Pattern[str] = _qualified_alias()


def _with_tier(name: str, effort: str) -> str | None:
    """``name``'s family at the tier ``effort`` selects, or None when ``name`` has no tier."""
    parsed = _family_and_tier(name)
    if parsed is None:
        return None
    family = parsed[0]
    return f"{family} ({_gemini_tier(effort, _FAMILY_TIERS[family])})"


def _agy_alias_target(model: str) -> str | None:
    """The display name ``model`` stands for, or None when models.yaml does not list it.

    A display name stands for itself and a short name for its display name. A short name
    or one of its spellings, with spaces or underscores for hyphens, may end in a release
    qualifier and then a tier suffix; it stands for its family at that tier. With a
    qualifier and no tier it takes Medium, or its family's first tier when the family has
    no Medium. A short name for a display name with no tier takes neither.
    """
    if model in _AGY_MODELS:
        return model
    key = model.strip().lower()
    if key in _MODEL_ALIASES:
        return _MODEL_ALIASES[key]
    match = _AGY_QUALIFIED_ALIAS.fullmatch(re.sub(r"[ _]+", "-", key))
    if match is None:
        return None
    stem, tier = match.groups()
    target = _MODEL_ALIASES.get(_AGY_SPELLINGS.get(stem, stem))
    if target is None:
        return None
    parsed = _family_and_tier(target)
    if parsed is None:
        return None
    if tier is None:
        tiers = _FAMILY_TIERS[parsed[0]]
        return f"{parsed[0]} ({'Medium' if 'Medium' in tiers else tiers[0]})"
    return _with_tier(target, tier)


def resolve_agy_model(
    model: str | None,
    effort: str | None = None,
    *,
    reapply_effort: bool = False,
) -> str:
    """Map a lionagi model spec and effort onto an `agy --model` display name.

    A display name agy serves is used as written; with ``reapply_effort=True`` an effort
    replaces its tier. A name models.yaml lists (see ``_agy_alias_target``) becomes its
    display name, at the tier ``effort`` selects when an effort is given. Any other name
    is returned exactly as written, for agy to run or to refuse: nothing here guesses
    which model a name meant, and an effort cannot be folded into a name whose tiers are
    unknown. No model given means the default model. See docs/internals/runtime.md for
    the precedence rules.
    """
    # Matched as a lowercase word. A blank effort, or one that is not a string, is no
    # effort, so the model's own tier applies.
    effort = (effort.strip().lower() or None) if isinstance(effort, str) else None
    if not model:
        model = _DEFAULT_MODEL
    if model in _AGY_MODELS:
        if reapply_effort and effort is not None:
            return _with_tier(model, effort) or model
        return model
    target = _agy_alias_target(model)
    if target is None:
        if effort is not None:
            log.warning(
                "agy model %r is not listed in models.yaml: it is sent as written, "
                "and effort %r is not applied to it",
                model,
                effort,
            )
        return model
    if effort is None:
        return target
    # A display name with no tier (Claude or GPT-OSS through agy) takes no effort.
    return _with_tier(target, effort) or target
