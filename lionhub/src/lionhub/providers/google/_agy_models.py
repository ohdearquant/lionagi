# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Model names for the Antigravity CLI, resolved without accessing a provider or account.

What agy serves is data, in this package's models.yaml under ``gemini_code``: each
Gemini family with the tiers agy serves for it, the display names that take no tier, the
short names, and the model a request that names none runs. A name
none of it lists is passed to agy as written, and agy says whether it serves it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from lionhub.providers._model_data import provider_models
from lionhub.providers.model_spec import _GEMINI_EFFORT_TIERS, _gemini_tier

__all__ = ("agy_serves_effort", "resolve_agy_model")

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


def _renamed_families() -> dict[str, str]:
    """Each family name agy no longer serves, to the name it serves that family under now."""
    renamed = _AGY_DATA.string_map("renamed_families")
    for former, current in renamed.items():
        if current not in _FAMILY_TIERS:
            raise _AGY_DATA.invalid(
                f"renamed_families.{former}", f"{current!r} is not a family this file lists"
            )
        if former in _FAMILY_TIERS:
            raise _AGY_DATA.invalid(
                f"renamed_families.{former}", f"{former!r} is still listed as a family"
            )
    return renamed


# Families agy has renamed, by their former display names without the tier.
_RENAMED_FAMILIES: dict[str, str] = _renamed_families()


def _current_name(name: str) -> str:
    """``name`` under its family's current name when it is a display name under a family
    name agy has since changed, at a tier the family still has; otherwise ``name``."""
    family, sep, rest = name.rpartition(" (")
    current = _RENAMED_FAMILIES.get(family) if sep else None
    if current is None:
        return name
    renamed = f"{current} ({rest}"
    return renamed if renamed in _AGY_MODELS else name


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
    """Each short name, lowercased, to its display name; and a short name whose display
    name has a tier, with each of its family's tiers as a suffix, to that tier."""
    listed = _AGY_DATA.string_map("aliases")
    aliases: dict[str, str] = {}

    def add(key: str, target: str) -> None:
        if aliases.get(key, target) != target:
            raise _AGY_DATA.invalid(
                "aliases", f"{key!r} stands for both {aliases[key]!r} and {target!r}"
            )
        aliases[key] = target

    for name, target in listed.items():
        if target not in _AGY_MODELS:
            raise _AGY_DATA.invalid(
                f"aliases.{name}", f"{target!r} is not a display name this file lists"
            )
        add(name.strip().lower(), target)
    for name, target in listed.items():
        parsed = _family_and_tier(target)
        if parsed is None:
            continue
        family = parsed[0]
        for tier in _FAMILY_TIERS[family]:
            add(f"{name.strip().lower()}-{tier.lower()}", f"{family} ({tier})")
    return aliases


# Short names, matched lowercased and without surrounding spaces.
_MODEL_ALIASES: dict[str, str] = _agy_aliases()


def _with_tier(name: str, effort: str) -> str | None:
    """``name``'s family at the tier ``effort`` selects, or None when ``name`` has no tier."""
    parsed = _family_and_tier(name)
    if parsed is None:
        return None
    family = parsed[0]
    return f"{family} ({_gemini_tier(effort, _FAMILY_TIERS[family])})"


def _agy_alias_target(model: str) -> str | None:
    """The display name ``model`` stands for, or None when models.yaml does not list it.

    A display name stands for itself. A short name, matched with case and surrounding
    spaces ignored, stands for its display name, and with a suffix naming one of its
    family's tiers (``gemini-4-neon-xhigh``) for its family at that tier. No other name
    is read as one of these: a retired id, a release qualifier or a tier the family does
    not have is sent to agy as written. A display name under a family's former name
    stands for the same tier under the family's current name.
    """
    model = _current_name(model)
    if model in _AGY_MODELS:
        return model
    return _MODEL_ALIASES.get(model.strip().lower())


def resolve_agy_model(
    model: str | None,
    effort: str | None = None,
    *,
    reapply_effort: bool = False,
) -> str:
    """Map a lionagi model spec and effort onto an `agy --model` display name.

    A display name agy serves is used as written; with ``reapply_effort=True`` an effort
    replaces its tier. A display name under a family name agy has since changed (one a
    run recorded before the rename) is first written under the family's current name.
    A name models.yaml lists (see ``_agy_alias_target``) becomes its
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
    model = _current_name(model)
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
    # A display name with no tier (an Orchestrator model through agy) takes no effort.
    return _with_tier(target, effort) or target


def agy_serves_effort(model: str | None, effort: str) -> bool:
    """Whether agy runs ``model`` at the tier ``effort`` asks for first.

    ``model`` is read as ``resolve_agy_model`` reads it: a display name, one under a
    family's former name, or a short name, and no model means the default model. True
    when the family it stands for has the first tier ``effort_tiers`` in models.yaml lists
    for ``effort``. False when the request would carry another tier instead, and for a
    model with no tier or one models.yaml does not list. An effort the table does not
    name is read as ``medium``, as ``resolve_agy_model`` reads it.
    """
    target = _agy_alias_target(model or _DEFAULT_MODEL)
    parsed = _family_and_tier(target) if target is not None else None
    if parsed is None:
        return False
    key = effort.strip().lower() if isinstance(effort, str) else ""
    preferred = _GEMINI_EFFORT_TIERS.get(key) or _GEMINI_EFFORT_TIERS["medium"]
    return preferred[0] in _FAMILY_TIERS[parsed[0]]


def _cli_model_report(
    model: str | None, effort: str | None, resolved: Mapping[str, Any]
) -> dict[str, object] | None:
    """The Antigravity model a profile runs, for ``profile.show``, with the command
    ``--check-availability`` runs for it: ``agy`` and the arguments the check builds for the
    profile's *resolved* settings on this host (``_agy_models_args``). None for a profile that
    does not run on Antigravity."""
    if not isinstance(model, str) or not model:
        return None
    from lionagi.service.connections.registry import EndpointRegistry
    from lionhub.providers.model_spec import (
        BACKENDS,
        PROVIDERS_EFFORT_VIA_MODEL_NAME,
        parse_model_spec,
    )

    provider, separator, _ = BACKENDS.get(model, model).partition("/")
    if (
        not separator
        or EndpointRegistry.canonical_provider(provider) not in PROVIDERS_EFFORT_VIA_MODEL_NAME
    ):
        return None

    from lionhub.providers.google.gemini_code import _agy_models_args
    from lionhub.tools._seatbelt import seatbelt_available

    selection = parse_model_spec(model)
    _, _, name = selection.model.partition("/")
    return {
        "name": resolve_agy_model(name, effort=effort or selection.effort),
        "availability": "not_checked",
        # agy's own flags; under the macOS sandbox the check runs it inside that sandbox.
        "check_command": ["agy", *_agy_models_args(not seatbelt_available(), resolved)],
    }
