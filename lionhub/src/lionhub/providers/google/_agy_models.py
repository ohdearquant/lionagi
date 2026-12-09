# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Model names for the Antigravity CLI, resolved without accessing a provider or account."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from lionhub.providers.model_spec import _clamp_gemini_effort

__all__ = ("resolve_agy_model",)

# `agy --model` wants an exact display name + effort suffix; unknown values pass
# through so agy surfaces a clear error rather than us silently forcing a default.
_AGY_MODELS: frozenset[str] = frozenset(
    {
        "Gemini 4 Argon (Medium)",
        "Gemini 4 Argon (High)",
        "Gemini 4 Argon (Low)",
        "Gemini 4 Neon (XHigh)",
        "Gemini 4 Neon (High)",
        "Gemini 4 Neon (Medium)",
        "Gemini 4 Neon (Low)",
        "Gemini 4 Carbon (High)",
        "Gemini 4 Carbon (Medium)",
        "Gemini 4 Carbon (Low)",
        "Gemini 4 Hydrogen (XHigh)",
        "Gemini 4 Hydrogen (High)",
        "Gemini 4 Hydrogen (Medium)",
        "Gemini 4 Hydrogen (Low)",
        "Gemini 3.8 Flash (Medium)",
        "Gemini 3.8 Flash (High)",
        "Gemini 3.8 Flash (Low)",
        "Gemini 3.6 Flash (Medium)",
        "Gemini 3.6 Flash (High)",
        "Gemini 3.6 Flash (Low)",
        "Gemini 3.5 Flash (Medium)",
        "Gemini 3.5 Flash (High)",
        "Gemini 3.5 Flash (Low)",
        "Gemini 3.1 Pro (Low)",
        "Gemini 3.1 Pro (High)",
        "Claude Sonnet 4.6 (Thinking)",
        "Claude Opus 4.6 (Thinking)",
        "GPT-OSS 120B (Medium)",
    }
)

# The Gemini 4 families `agy models` lists, by the word that names each, and whether the
# family has an XHigh tier above High. A name for any other Gemini 4 family is passed
# through to agy rather than resolved to one of these.
_GEMINI_4_FAMILIES: dict[str, bool] = {
    "argon": False,
    "neon": True,
    "carbon": False,
    "hydrogen": True,
}
# Display-name prefixes that take an effort tier: (prefix, is_pro, has_xhigh).
_TIERED_FAMILIES: tuple[tuple[str, bool, bool], ...] = (
    *((f"Gemini 4 {word.title()}", False, xhigh) for word, xhigh in _GEMINI_4_FAMILIES.items()),
    ("Gemini 3.8 Flash", False, False),
    ("Gemini 3.6 Flash", False, False),
    ("Gemini 3.5 Flash", False, False),
    ("Gemini 3.1 Pro", True, False),
)


def _gemini_4_aliases(word: str, has_xhigh: bool) -> dict[str, str]:
    """``gemini-4-<word>`` and ``<word>``, bare (High) and with each tier the family has."""
    family = f"Gemini 4 {word.title()}"
    tiers = ("low", "medium", "high", "xhigh") if has_xhigh else ("low", "medium", "high")
    aliases: dict[str, str] = {}
    for stem in (f"gemini-4-{word}", word):
        aliases[stem] = f"{family} (High)"
        for tier in tiers:
            aliases[f"{stem}-{tier}"] = f"{family} ({'XHigh' if tier == 'xhigh' else tier.title()})"
    return aliases


_MODEL_ALIASES: dict[str, str] = {
    # Neon, Carbon and Hydrogen: a bare id resolves to the High tier, like Argon below;
    # suffixed forms map to their exact tier.
    **{
        alias: display
        for family, xhigh in _GEMINI_4_FAMILIES.items()
        for alias, display in _gemini_4_aliases(family, xhigh).items()
    },
    "gemini-4": "Gemini 4 Argon (High)",
    # Current default flash family. Google documents Low, Medium, and High
    # thinking levels; the bare id resolves to Medium.
    "gemini-3.8-flash": "Gemini 3.8 Flash (Medium)",
    "gemini-3.8-flash-high": "Gemini 3.8 Flash (High)",
    "gemini-3.8-flash-medium": "Gemini 3.8 Flash (Medium)",
    "gemini-3.8-flash-low": "Gemini 3.8 Flash (Low)",
    # Legacy 3.6 spelling stays mapped for saved specs. Gemini carries effort
    # as the model-id suffix (no separate --effort), so a bare id resolves to
    # the strong tier by default. Suffixed forms map to their exact tier.
    "gemini-3.6-flash": "Gemini 3.6 Flash (High)",
    "gemini-3.6-flash-high": "Gemini 3.6 Flash (High)",
    "gemini-3.6-flash-medium": "Gemini 3.6 Flash (Medium)",
    "gemini-3.6-flash-low": "Gemini 3.6 Flash (Low)",
    "gemini-3.6": "Gemini 3.6 Flash (High)",
    # flash family -> default medium effort
    "gemini-3-flash-preview": "Gemini 3.5 Flash (Medium)",
    "gemini-3-flash": "Gemini 3.5 Flash (Medium)",
    "gemini-3.5-flash": "Gemini 3.5 Flash (Medium)",
    "gemini-2.5-flash": "Gemini 3.5 Flash (Medium)",
    "gemini-1.5-flash": "Gemini 3.5 Flash (Medium)",
    "gemini-flash": "Gemini 3.8 Flash (Medium)",
    "flash": "Gemini 3.8 Flash (Medium)",
    # pro family -> strong (High): pro is chosen when the caller wants depth
    "gemini-3-pro-preview": "Gemini 3.1 Pro (High)",
    "gemini-3-pro": "Gemini 3.1 Pro (High)",
    "gemini-3.1-pro": "Gemini 3.1 Pro (High)",
    "gemini-2.5-pro": "Gemini 3.1 Pro (High)",
    "gemini-1.5-pro": "Gemini 3.1 Pro (High)",
    "gemini-pro": "Gemini 3.1 Pro (High)",
    "pro": "Gemini 3.1 Pro (High)",
    # cross-family models agy can also route to
    "claude-opus": "Claude Opus 4.6 (Thinking)",
    "opus": "Claude Opus 4.6 (Thinking)",
    "claude-sonnet": "Claude Sonnet 4.6 (Thinking)",
    "sonnet": "Claude Sonnet 4.6 (Thinking)",
    "gpt-oss": "GPT-OSS 120B (Medium)",
    "gpt-oss-120b": "GPT-OSS 120B (Medium)",
}


def _with_tier(name: str, effort: str) -> str | None:
    """``name``'s family with the tier ``effort`` selects, or None when it has no tiers."""
    for prefix, is_pro, has_xhigh in _TIERED_FAMILIES:
        if name.startswith(prefix):
            return f"{prefix} ({_clamp_gemini_effort(effort, is_pro, has_xhigh=has_xhigh)})"
    return None


# Compatibility spellings are formed only from a declared family. A tier or
# release qualifier applies to a whole alias, never to a fragment of a model ID.
_AGY_COMPAT_NAMES = {
    "gemini-v4": "gemini-4",
    **{f"gemini-{family}": family for family in _GEMINI_4_FAMILIES},
    **{f"{family}-4": family for family in _GEMINI_4_FAMILIES},
}
_AGY_QUALIFIED_ALIAS = re.compile(
    r"(.+?)(?:-(?:preview|latest|exp|experimental))?(?:-(low|medium|high|xhigh|max|ultra))?"
)


def _agy_alias_target(model: str) -> str | None:
    if model in _AGY_MODELS:
        return model
    key = model.strip().lower()
    if key in _MODEL_ALIASES:
        return _MODEL_ALIASES[key]
    normalized = re.sub(r"[ _]+", "-", key)
    match = _AGY_QUALIFIED_ALIAS.fullmatch(normalized)
    if match is None:
        return None
    stem, tier = match.groups()
    target = _MODEL_ALIASES.get(_AGY_COMPAT_NAMES.get(stem, stem))
    if target is None:
        return None
    default = "low" if target.startswith("Gemini 3.1 Pro") else "medium"
    return _with_tier(target, tier or default)


def resolve_agy_model(
    model: str | None,
    effort: str | None = None,
    *,
    reapply_effort: bool = False,
) -> str:
    """Map a lionagi model spec + effort onto an exact `agy --model` display name (effort folds into
    the Low/Medium/High suffix; see docs/internals/runtime.md for the precedence rules)."""
    # Matched as a lowercase word. A blank effort, or one that is not a string, is no
    # effort, so the model's default tier applies.
    effort = (effort.strip().lower() or None) if isinstance(effort, str) else None
    if not model:
        model = "gemini-4-argon"
    if model in _AGY_MODELS:
        if reapply_effort and effort is not None:
            return _with_tier(model, effort) or model
        return model
    target = _agy_alias_target(model)
    if target is None:
        return model
    return (_with_tier(target, effort) or target) if effort is not None else target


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
