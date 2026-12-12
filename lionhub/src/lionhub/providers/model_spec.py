# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The CLI providers' tables and ``parse_model_spec``.

Effort ceilings per model and the clamps that apply them, the request field each CLI
provider takes effort in, the kwargs a yolo, bypass or fast run sets, the bare-name
aliases, and the parser that turns ``provider/model-effort`` into a model and an effort.
The effort vocabulary and the model-name suffix grammar stay in
``lionagi.service.providers``, and ``iModel`` reads the effort field from the selected
endpoint class, so the core holds none of these tables.

What these tables know about the vendors' models (the codex effort ceilings, Claude's
model family words and effort aliases, the Gemini effort tiers, the model each bare spec
runs) is data in the provider packages' ``models.yaml`` files, read here at import. The
request fields and kwargs stay in this module, because they change only with the
adapters' code. A model those files do not list is passed to its provider as written.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from lionagi.service.providers import normalize_effort, split_effort_suffix
from lionhub.providers._model_data import ModelDataError, provider_models

__all__ = (
    "BACKENDS",
    "CLI_PROVIDERS",
    "ModelSpec",
    "PROVIDER_BYPASS_KWARGS",
    "PROVIDER_EFFORT_KWARG",
    "PROVIDER_FAST_KWARGS",
    "PROVIDER_REPO_KWARG",
    "PROVIDER_TO_ALIAS",
    "PROVIDER_YOLO_KWARGS",
    "PROVIDERS_EFFORT_VIA_MODEL_NAME",
    "PROVIDERS_NO_EFFORT",
    "codex_unset_effort_default",
    "parse_model_spec",
    "reclamp_effort_for_model",
)

_ANTHROPIC_PACKAGE = "lionhub.providers.anthropic"
_GOOGLE_PACKAGE = "lionhub.providers.google"
_OPENAI_PACKAGE = "lionhub.providers.openai"
_PI_PACKAGE = "lionhub.providers.pi"

# Codex reasoning-effort ceilings are model-dependent. They are data, in
# lionhub/providers/openai/models.yaml under codex.effort_ceilings: when codex ships a
# model, it is added there or treated as unknown. For an unknown model an EXPLICIT effort
# passes through unclamped (the caller asked for it), while codex_unset_effort_default
# emits nothing, since no ceiling knowledge means no guessing. See
# docs/internals/runtime.md.
_CODEX_MODELS = provider_models(_OPENAI_PACKAGE, "codex")
_CODEX_CEILING_LEVELS = ("ultra", "max", "xhigh")


def _codex_ceilings() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """The models at each codex effort ceiling, ultra, max and xhigh, as models.yaml lists them."""
    ceilings = _CODEX_MODELS.section("effort_ceilings", required=True)
    unknown = sorted(set(ceilings.keys()) - set(_CODEX_CEILING_LEVELS))
    if unknown:
        raise ceilings.invalid(
            unknown[0], "not a ceiling; the ceilings are " + ", ".join(_CODEX_CEILING_LEVELS)
        )
    levels = tuple(frozenset(ceilings.strings(level)) for level in _CODEX_CEILING_LEVELS)
    seen: dict[str, str] = {}
    for level, models in zip(_CODEX_CEILING_LEVELS, levels, strict=True):
        for model in sorted(models):
            if model != _clamp_name(model):
                raise ceilings.invalid(level, f"{model!r} is not a lowercase model name")
            if model in seen:
                raise ceilings.invalid(level, f"{model!r} is also listed under {seen[model]}")
            seen[model] = level
    return levels


_CLAMP_IGNORED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _clamp_name(text: str) -> str:
    """``text`` as the effort clamp compares it: lowercased, without control or format
    characters and without surrounding whitespace, so a name carrying them is clamped
    as the bare name is rather than passing the clamp to the CLI."""
    kept = "".join(c for c in text if unicodedata.category(c) not in _CLAMP_IGNORED_CATEGORIES)
    return kept.strip().lower()


_CODEX_ULTRA_MODELS, _CODEX_MAX_ONLY_MODELS, _CODEX_XHIGH_CEILING_MODELS = _codex_ceilings()
_CODEX_NO_MINIMAL_MODELS = frozenset(_CODEX_MODELS.strings("no_minimal_effort"))
# Models whose effort ceiling the tables above actually know.
_CODEX_KNOWN_EFFORT_MODELS = (
    _CODEX_ULTRA_MODELS | _CODEX_MAX_ONLY_MODELS | _CODEX_XHIGH_CEILING_MODELS
)


def _clamp_codex_effort(effort: str, model: str | None) -> str:
    """Clamp max/ultra down to the target codex model's supported ceiling."""
    if not isinstance(effort, str):
        # Left for the request's own validation to refuse.
        return effort
    name = _clamp_name(effort)
    if name not in ("max", "ultra"):
        return effort
    model_part = _clamp_name((model or "").split("/", 1)[-1])
    if model_part in _CODEX_XHIGH_CEILING_MODELS:
        return "xhigh"
    if name == "ultra" and model_part in _CODEX_MAX_ONLY_MODELS:
        return "max"
    return effort


# The class method a codex endpoint class offers for the effort to emit when a request sets
# none. The core reaches it by this name through the provider catalog; the hub's tests pin it.
_CODEX_UNSET_EFFORT_METHOD = "unset_reasoning_effort"


def codex_unset_effort_default(
    model: str,
    profile_overrides: dict | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Effort to emit for a codex request whose caller set none.

    With no explicit override the codex CLI falls back to the global config's
    ``model_reasoning_effort``, a value tuned for the config's own default
    model rather than the model this request resolved, and an over-ceiling
    value is rejected by the API (a global ``ultra`` reaching
    gpt-5.3-codex-spark, whose ceiling is ``xhigh``). Emitting that same global
    value pre-clamped keeps the intended depth while staying inside the
    resolved model's vocabulary. A profile that pins ``model_reasoning_effort``
    keeps its pin; no global value means codex's own built-in default applies.

    Ceilings come from the hand-typed tables above, and a model they don't know
    gets nothing emitted. For an unknown or custom (``model_providers``) model
    this returns None, so the child reads the global value unclamped and an
    over-ceiling setting is rejected exactly as it was before. This protects the
    models it knows, not every model. Guessing a ceiling would be worse: it
    would silently downgrade a model legitimately capable of the configured
    depth. The table is the boundary of the guarantee, and widening the
    guarantee means widening the table.

    The policy comes from the codex adapter, so this module names no provider
    implementation: the default provider catalog's codex endpoint class supplies
    it through its ``unset_reasoning_effort`` class method. This returns
    ``None``, and so emits nothing, when that catalog has no codex provider,
    when the hub is not installed (``MissingFeatureError``), when the codex
    provider cannot be activated (``ProviderActivationError``), and when the
    endpoint class offers no such method. That hides nothing a launch would
    report: a real codex launch resolves the same catalog and raises the same
    typed error itself, and with no effort emitted the codex CLI reads its own
    config as it would without this default. Any other failure propagates.

    ``env`` is the environment the spawned codex process will run under, when
    the caller knows it. A request may carry a complete replacement
    environment, and the config codex reads is the one THAT environment names:
    resolving against our own would clamp against a file the child never opens
    while leaving unclamped the one it does.
    """
    from lionagi._feature_errors import MissingFeatureError
    from lionagi._provider_errors import ProviderActivationError
    from lionagi.service.connections import _provider_compat

    try:
        declaration = _provider_compat.default_provider_catalog().endpoint("codex")
        if declaration is None:
            return None
        endpoint_class = declaration.factory()
    except (MissingFeatureError, ProviderActivationError):
        return None
    policy = getattr(endpoint_class, _CODEX_UNSET_EFFORT_METHOD, None)
    if not callable(policy):
        return None
    return policy(model, profile_overrides, env)


def _codex_unset_effort_from_reader(
    model: str,
    profile_overrides: dict | None,
    env: Mapping[str, str] | None,
    *,
    read_global_effort: Callable[[Mapping[str, str] | None], str | None],
) -> str | None:
    if profile_overrides and "model_reasoning_effort" in profile_overrides:
        return None
    global_effort = normalize_effort(read_global_effort(env))
    if global_effort is None:
        return None
    model_part = (model or "").split("/", 1)[-1]
    if model_part not in _CODEX_KNOWN_EFFORT_MODELS:
        return None
    if model_part in _CODEX_NO_MINIMAL_MODELS and global_effort == "minimal":
        return None
    return _clamp_codex_effort(global_effort, model)


def reclamp_effort_for_model(provider: str, effort: str | None, model: str | None) -> str | None:
    """Re-clamp an effort that was resolved against a DIFFERENT model.

    A persisted effort carries the ceiling of the model it was resolved for;
    replaying it onto another model can exceed that model's ceiling (an
    ``ultra`` resolved for gpt-5.6-sol replayed on gpt-5.3-codex-spark).
    Callers that swap a model under an existing effort re-clamp here. An alias
    (``openai-codex``) is clamped as the provider it names.
    """
    if effort is None:
        return None
    from lionagi.service.connections.registry import EndpointRegistry

    provider = EndpointRegistry.canonical_provider(provider or "")
    if provider == "codex":
        return _clamp_codex_effort(effort, model)
    if provider in _CLAUDE_PROVIDER_NAMES:
        return _clamp_claude_effort(effort, model or "")
    return effort


# Claude's model data is in lionhub/providers/anthropic/models.yaml under claude_code.
_CLAUDE_MODELS = provider_models(_ANTHROPIC_PACKAGE, "claude_code")

# lionagi effort levels Claude has no tier for, and the tier sent in their place: Claude
# has no ultra, so ultra is sent as max. Every other level is sent as asked on every
# model, listed or not; a model that does not take a level is refused by the CLI.
_CLAUDE_EFFORT_ALIASES: Mapping[str, str] = MappingProxyType(
    _CLAUDE_MODELS.string_map("effort_aliases")
)


def _clamp_claude_effort(effort: str, model: str) -> str:
    """The level Claude is sent for ``effort``: one Claude has no tier for becomes the tier
    ``effort_aliases`` names (``ultra`` becomes ``max``), and any other is sent as asked.

    ``model`` does not change the answer: which levels a Claude model takes is the
    provider's to say. It stays a parameter so every effort clamp is called alike.
    """
    if not isinstance(effort, str):
        # Left for the request's own validation to refuse.
        return effort
    return _CLAUDE_EFFORT_ALIASES.get(effort, effort)


# The Messages API route's model data is in lionhub/providers/anthropic/models.yaml under
# anthropic: the models served without an xhigh tier, for which an inherited xhigh is sent
# as high because no CLI answers for the level on that route.
def _anthropic_no_xhigh_models() -> tuple[str, ...]:
    section = provider_models(_ANTHROPIC_PACKAGE, "anthropic")
    models = section.strings("no_xhigh_effort")
    for model in models:
        if model != _clamp_name(model):
            raise section.invalid("no_xhigh_effort", f"{model!r} is not a lowercase model name")
    return models


_ANTHROPIC_NO_XHIGH_MODELS = _anthropic_no_xhigh_models()


def _clamp_claude_api_effort(effort: str, model: str) -> str:
    """The level the Messages API is sent for an effort a resumed run inherited.

    A level Claude has no tier for becomes the tier ``effort_aliases`` names, as on the
    CLI. ``xhigh`` becomes ``high`` when ``model`` is one ``no_xhigh_effort`` lists, or a
    dated release of one (the listed name followed by ``-``). Any other level, and
    ``xhigh`` on any other model, is sent as asked.
    """
    effort = _clamp_claude_effort(effort, model)
    if effort != "xhigh":
        return effort
    name = _clamp_name((model or "").split("/", 1)[-1])
    for listed in _ANTHROPIC_NO_XHIGH_MODELS:
        if name == listed or name.startswith(listed + "-"):
            return "high"
    return effort


# agy has no effort kwarg: effort is baked into the --model name as a tier. The tiers each
# lionagi effort level asks for, in order of preference, are data in
# lionhub/providers/google/models.yaml under gemini_code.effort_tiers. See
# docs/internals/runtime.md.
def _gemini_effort_tiers() -> Mapping[str, tuple[str, ...]]:
    tiers = provider_models(_GOOGLE_PACKAGE, "gemini_code").section("effort_tiers", required=True)
    table = {effort: tiers.strings(effort, required=True) for effort in tiers.keys()}
    for effort, preferred in table.items():
        if not preferred:
            raise tiers.invalid(effort, "expected at least one tier")
    if "medium" not in table:
        # An effort level the table does not name asks for what medium asks for.
        raise tiers.invalid("medium", "missing")
    return MappingProxyType(table)


_GEMINI_EFFORT_TIERS = _gemini_effort_tiers()
# The tiers of a Gemini family that has Low, Medium and High and nothing else.
_GEMINI_THREE_TIERS: tuple[str, ...] = ("Low", "Medium", "High")


def _gemini_tier(effort: str, tiers: Sequence[str]) -> str:
    """The tier a family with ``tiers`` is asked for at ``effort``: the first of the
    effort's preferred tiers the family has, else the first preferred tier, which agy
    then refuses. An effort level the table does not name is read as ``medium``."""
    preferred = _GEMINI_EFFORT_TIERS.get(effort) or _GEMINI_EFFORT_TIERS["medium"]
    for tier in preferred:
        if tier in tiers:
            return tier
    return preferred[0]


# The tier each effort level selects on a family with Low, Medium and High.
_GEMINI_EFFORT_CLAMP: dict[str, str] = {
    effort: _gemini_tier(effort, _GEMINI_THREE_TIERS) for effort in _GEMINI_EFFORT_TIERS
}


# Efforts that take an XHigh tier on a family that has one.
_GEMINI_XHIGH_EFFORTS: frozenset[str] = frozenset(
    effort for effort, preferred in _GEMINI_EFFORT_TIERS.items() if preferred[0] == "XHigh"
)


def _clamp_gemini_effort(effort: str, is_pro: bool, *, has_xhigh: bool = False) -> str:
    """The agy tier for ``effort`` on a family described by flags: Low, Medium and High,
    with no Medium for Pro (``is_pro``) and with XHigh for ``has_xhigh``."""
    tiers = ("Low", "High") if is_pro else _GEMINI_THREE_TIERS
    if has_xhigh:
        tiers = (*tiers, "XHigh")
    return _gemini_tier(effort, tiers)


# CLI providers use subprocess auth; api_key is a placeholder. Passing a placeholder to API providers OVERRIDES key resolution.
CLI_PROVIDERS: frozenset[str] = frozenset(
    {
        "claude_code",
        "claude-code",
        "claude",
        "codex",
        "gemini_code",
        "gemini-code",
        "gemini_cli",
        "gemini-cli",
        "pi",
    }
)


PROVIDER_EFFORT_KWARG: dict[str, str] = {
    "claude-code": "effort",
    "claude_code": "effort",
    "claude": "effort",
    "codex": "reasoning_effort",
    "pi": "thinking",
}

# Every CLI provider's request model runs its subprocess against a `repo`
# field that defaults to the calling process's cwd (CodexCodeRequest,
# ClaudeCodeRequest, GeminiCodeRequest, PiCodeRequest all declare
# `repo: Path = Field(default_factory=Path.cwd, exclude=True)`), so an agent
# assigned a workspace needs that value forwarded explicitly.
PROVIDER_REPO_KWARG: dict[str, str] = {p: "repo" for p in CLI_PROVIDERS}

# agy-backed aliases fold effort into the resolved --model name via resolve_agy_model
# instead of a kwarg — classified separately from PROVIDER_EFFORT_KWARG below.
PROVIDERS_EFFORT_VIA_MODEL_NAME: frozenset[str] = frozenset(
    {
        "gemini_code",
        "gemini-code",
        "gemini_cli",
        "gemini-cli",
    }
)

# Bare "gemini" is the direct Google API provider, distinct from the agy CLI
# above, and has no effort concept at all.
PROVIDERS_NO_EFFORT: frozenset[str] = frozenset(
    {
        "gemini",
    }
)

# Invariant: the three provider-effort classifications above are mutually exclusive; RuntimeError (not assert) survives -O.
_overlap = (
    (PROVIDERS_NO_EFFORT & set(PROVIDER_EFFORT_KWARG))
    | (PROVIDERS_NO_EFFORT & PROVIDERS_EFFORT_VIA_MODEL_NAME)
    | (set(PROVIDER_EFFORT_KWARG) & PROVIDERS_EFFORT_VIA_MODEL_NAME)
)
if _overlap:
    raise RuntimeError(
        f"Provider classification conflict: {_overlap!r} appear in more than one "
        "of PROVIDERS_NO_EFFORT, PROVIDER_EFFORT_KWARG, PROVIDERS_EFFORT_VIA_MODEL_NAME"
    )
del _overlap

# ── Per-provider yolo kwargs ──────────────────────────────────────────────

PROVIDER_YOLO_KWARGS: dict[str, dict] = {
    "claude-code": {"permission_mode": "bypassPermissions"},
    "claude_code": {"permission_mode": "bypassPermissions"},
    "claude": {"permission_mode": "bypassPermissions"},
    "codex": {"full_auto": True, "skip_git_repo_check": True},
    "gemini-cli": {"yolo": True},
    "gemini_cli": {"yolo": True},
    "gemini_code": {"yolo": True},
    "gemini-code": {"yolo": True},
    "pi": {"no_tools": False},
}

PROVIDER_BYPASS_KWARGS: dict[str, dict] = {
    "claude-code": {"permission_mode": "bypassPermissions"},
    "claude_code": {"permission_mode": "bypassPermissions"},
    "claude": {"permission_mode": "bypassPermissions"},
    "codex": {"bypass_approvals": True, "skip_git_repo_check": True},
    "gemini-cli": {"yolo": True},
    "gemini_cli": {"yolo": True},
    "gemini_code": {"yolo": True},
    "gemini-code": {"yolo": True},
    "pi": {"no_tools": False},
}


def _validate_provider_permission_tables(
    cli_providers: set[str] | frozenset[str],
    yolo_kwargs: dict[str, dict],
    bypass_kwargs: dict[str, dict],
) -> None:
    """Raise when a CLI provider is absent from a permission capability table."""
    missing = {
        "PROVIDER_YOLO_KWARGS": sorted(cli_providers - yolo_kwargs.keys()),
        "PROVIDER_BYPASS_KWARGS": sorted(cli_providers - bypass_kwargs.keys()),
    }
    missing = {table: providers for table, providers in missing.items() if providers}
    if missing:
        details = "; ".join(
            f"{table} missing {providers!r}" for table, providers in missing.items()
        )
        raise RuntimeError(f"Provider permission table incomplete: {details}")


# Missing entries silently downgrade execution permissions, so capability table
# drift must fail at import rather than at the first tool call.
_validate_provider_permission_tables(
    CLI_PROVIDERS,
    PROVIDER_YOLO_KWARGS,
    PROVIDER_BYPASS_KWARGS,
)

# fast_mode: route codex via OpenAI priority tier (lower latency, same effort)
# No-op for providers that don't support service_tier.
PROVIDER_FAST_KWARGS: dict[str, dict] = {
    "codex": {"fast_mode": True},
}

PROVIDER_TO_ALIAS: dict[str, str] = {
    "claude_code": "claude",
    "codex": "codex",
    "gemini_code": "gemini-code",
    "pi": "pi",
}

# ── Aliases (bare name → provider/model) ──────────────────────────────────


def _backends() -> dict[str, str]:
    """Each provider's ``bare_specs``, mapped to the provider and its ``default_model``."""
    backends: dict[str, str] = {}
    for package, provider in (
        (_ANTHROPIC_PACKAGE, "claude_code"),
        (_OPENAI_PACKAGE, "codex"),
        (_GOOGLE_PACKAGE, "gemini_code"),
        (_PI_PACKAGE, "pi"),
    ):
        models = provider_models(package, provider)
        default_model = models.string("default_model")
        for spec in models.strings("bare_specs", required=True):
            if spec in backends:
                raise ModelDataError(
                    f"bare spec {spec!r} is named by both {backends[spec]!r} and "
                    f"{provider}/{default_model}"
                )
            backends[spec] = f"{provider}/{default_model}"
    return backends


BACKENDS: dict[str, str] = _backends()


# ── Parsing ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ModelSpec:
    """Parsed model spec: raw model string (for iModel) + extracted effort."""

    model: str  # "claude/opus-4-7" or "codex/gpt-5.4" — passed to iModel as-is
    effort: str | None  # extracted effort or None

    def __str__(self) -> str:
        if self.effort:
            return f"{self.model}-{self.effort}"
        return self.model


_CLAUDE_MODEL_PREFIXES: tuple[str, ...] = _CLAUDE_MODELS.strings("model_families", required=True)


_CLAUDE_PROVIDER_NAMES = frozenset(
    {
        "claude",
        "claude-code",
        "claude_code",
    }
)


def _normalize_model(spec_or_model: str, provider_hint: str | None = None) -> str:
    """Normalize model name: prefixes bare Claude model names (e.g. 'opus-4-7' → 'claude-opus-4-7')."""
    if "/" in spec_or_model:
        prov, model = spec_or_model.split("/", 1)
        normalized = _normalize_model_name(model, prov)
        return f"{prov}/{normalized}"
    return _normalize_model_name(spec_or_model, provider_hint)


def _normalize_model_name(model: str, provider_hint: str | None = None) -> str:
    """Normalize bare model name (no provider prefix)."""
    from lionagi.service.connections.registry import EndpointRegistry

    # Folded as the endpoint match folds it, so "Claude/opus-4-7" builds as "claude/opus-4-7".
    if (
        provider_hint
        and EndpointRegistry.canonical_provider(provider_hint) in _CLAUDE_PROVIDER_NAMES
    ):
        for prefix in _CLAUDE_MODEL_PREFIXES:
            if model.startswith(prefix) and model != prefix:
                return f"claude-{model}"
    return model


def parse_model_spec(spec: str) -> ModelSpec:
    """Parse provider/model-effort spec: strip effort suffix, expand aliases, validate effort support."""
    if spec in BACKENDS:
        return ModelSpec(model=BACKENDS[spec], effort=None)

    has_provider = "/" in spec
    provider_raw = spec.split("/")[0] if has_provider else spec
    # Match against the model part alone: the provider's own slash must not count
    # against split_effort_suffix's namespaced-id test, or no spec would ever split.
    model_part = spec.split("/", 1)[1] if has_provider else spec

    split = split_effort_suffix(model_part)
    if split is not None:
        name, raw_effort = split
        effort = normalize_effort(raw_effort)

        from lionagi.service.connections.registry import EndpointRegistry

        # Folded as the endpoint match folds it, so an alias such as "gemini-api" is refused
        # as the provider it names.
        provider = EndpointRegistry.canonical_provider(provider_raw) if has_provider else None
        if provider in PROVIDERS_EFFORT_VIA_MODEL_NAME:
            from lionhub.providers.google._agy_models import _agy_alias_target

            # The suffix is part of a custom model's literal name. Only a
            # recognized family gives it a meaning as a separate effort.
            if _agy_alias_target(name) is None:
                return ModelSpec(model=spec, effort=None)
        if provider in PROVIDERS_NO_EFFORT:
            raise ValueError(
                f"Provider '{provider_raw}' does not support effort levels. "
                f"Remove '-{effort}' from '{spec}'."
            )
        model_clean = f"{provider_raw}/{name}" if has_provider else name
        return ModelSpec(model=_normalize_model(model_clean, provider_raw), effort=effort)

    return ModelSpec(model=_normalize_model(spec, provider_raw), effort=None)
