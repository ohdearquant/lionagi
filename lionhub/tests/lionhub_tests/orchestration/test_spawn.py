# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for lionhub.orchestration.spawn — parse_model_spec, build_imodel_from_spec,
and resolve_persisted_effort."""

import pytest

from lionhub.orchestration.spawn import build_imodel_from_spec, parse_model_spec
from tests._cli_logging_test_support import _restore_cli_logging as _restore_cli_logging


def test_parse_model_spec_folds_effort_suffix_for_gemini_code():
    """gemini-code now supports effort levels — folded into the agy model-name
    suffix downstream via resolve_agy_model — so an embedded '-high' suffix
    parses instead of raising."""
    ms = parse_model_spec("gemini-code/gemini-3.1-pro-high")
    assert ms.model == "gemini-code/gemini-3.1-pro"
    assert ms.effort == "high"


def test_parse_model_spec_normalizes_mixed_case_effort_suffix():
    ms = parse_model_spec("codex/gpt-5.4-Max")

    assert ms.model == "codex/gpt-5.4"
    assert ms.effort == "max"


@pytest.mark.parametrize("provider", ["gemini", "gemini-api", "Gemini"])
def test_parse_model_spec_rejects_effort_for_bare_gemini_provider(provider):
    """The bare 'gemini' provider (direct Google API, not the agy CLI) still
    does not support effort levels — ValueError is raised, for its alias and
    any letter case of it too."""
    with pytest.raises(ValueError, match="does not support effort"):
        parse_model_spec(f"{provider}/gemini-3.1-pro-high")


@pytest.mark.parametrize("provider", ["claude", "Claude", "CLAUDE_CODE", "Claude-Code"])
@pytest.mark.parametrize(("model", "effort"), [("opus-4-7", None), ("opus-4-7-high", "high")])
def test_parse_model_spec_names_a_claude_model_in_any_letter_case_of_its_provider(
    provider, model, effort
):
    """A bare Claude model name gains its ``claude-`` prefix under any letter case of a Claude
    provider name, as the endpoint match folds the provider."""
    ms = parse_model_spec(f"{provider}/{model}")

    assert ms.model == f"{provider}/claude-opus-4-7"
    assert ms.effort == effort


@pytest.mark.parametrize("provider", ["anthropic", "codex", "openrouter"])
def test_parse_model_spec_leaves_a_bare_claude_name_alone_under_another_provider(provider):
    """Only a Claude provider name gives a bare Claude model name its ``claude-`` prefix."""
    assert parse_model_spec(f"{provider}/opus-4-7").model == f"{provider}/opus-4-7"


def test_build_imodel_from_spec_maps_effort_and_yolo_without_network(monkeypatch):
    """build_imodel_from_spec passes correct kwargs to iModel for codex+xhigh+yolo."""
    import lionhub.orchestration.spawn as pmod
    from lionagi.testing import IModelKwargCaptor

    captor = IModelKwargCaptor.fresh()
    monkeypatch.setattr(pmod, "iModel", captor)

    build_imodel_from_spec("codex/gpt-5.4-xhigh", yolo=True, theme="dark")

    assert len(captor.captures) == 1
    kwargs = captor.captures[0]
    assert kwargs["model"] == "codex/gpt-5.4"
    assert kwargs.get("reasoning_effort") == "xhigh"
    assert kwargs.get("full_auto") is True
    assert kwargs.get("skip_git_repo_check") is True
    assert kwargs.get("cli_display_theme") == "dark"


# resolve_persisted_effort — tests against the helper directly
# These test the actual production function, not a hand-rolled copy of the
# agent.py logic. Moving the PROVIDERS_NO_EFFORT reset back under the iModel
# guard in the helper will break these tests immediately.


def test_resolve_persisted_effort_gemini_returns_none():
    """Gemini + effort='high' must resolve to None regardless of chat_model type (gemini returns str)."""
    from lionhub.orchestration.spawn import (
        PROVIDER_EFFORT_KWARG,
        PROVIDERS_NO_EFFORT,
        build_chat_model,
        resolve_persisted_effort,
    )

    provider = "gemini"
    model = "gemini-3.1-pro"

    assert provider in PROVIDERS_NO_EFFORT
    assert provider not in PROVIDER_EFFORT_KWARG

    chat_model = build_chat_model(provider, model, False, False, None, "high", False)

    # gemini returns str (no extra flags → empty extra → str branch)
    assert isinstance(chat_model, str), (
        f"Expected str from build_chat_model for gemini with no extra flags, got {type(chat_model)}"
    )

    result = resolve_persisted_effort(provider, chat_model, "high")
    assert result is None, f"resolve_persisted_effort must return None for gemini, got {result!r}"


def test_resolve_persisted_effort_codex_max_clamps_to_xhigh():
    """codex + effort='max' resolves to 'xhigh' (build_chat_model clamps max→xhigh in the iModel kwargs)."""
    from lionagi import iModel
    from lionhub.orchestration.spawn import (
        PROVIDER_EFFORT_KWARG,
        PROVIDERS_NO_EFFORT,
        build_chat_model,
        resolve_persisted_effort,
    )

    provider = "codex"
    model = "gpt-5.3-codex-spark"

    assert provider in PROVIDER_EFFORT_KWARG
    assert provider not in PROVIDERS_NO_EFFORT

    chat_model = build_chat_model(provider, model, False, False, None, "max", False)

    # codex returns iModel (reasoning_effort kwarg present → extra non-empty)
    assert isinstance(chat_model, iModel), (
        f"Expected iModel for codex with effort kwarg, got {type(chat_model)}"
    )

    result = resolve_persisted_effort(provider, chat_model, "max")
    assert result == "xhigh", (
        f"resolve_persisted_effort must return 'xhigh' for codex max, got {result!r}"
    )


def test_resolve_persisted_effort_no_effort_wins_over_imodel():
    """PROVIDERS_NO_EFFORT overrides even an iModel with an effort kwarg (defence-in-depth)."""
    from lionhub.orchestration.spawn import resolve_persisted_effort

    class _FakeEndpointConfig:
        kwargs = {"reasoning_effort": "xhigh"}
        provider = "fake_no_effort_provider"

    class _FakeEndpoint:
        config = _FakeEndpointConfig()

    class _FakeIModel:
        endpoint = _FakeEndpoint()

    # Patch PROVIDERS_NO_EFFORT for the duration of this call only.
    import lionhub.orchestration.spawn as pmod

    original = pmod.PROVIDERS_NO_EFFORT
    try:
        pmod.PROVIDERS_NO_EFFORT = frozenset({"fake_no_effort_provider"})
        result = resolve_persisted_effort("fake_no_effort_provider", _FakeIModel(), "xhigh")
    finally:
        pmod.PROVIDERS_NO_EFFORT = original

    assert result is None, (
        f"PROVIDERS_NO_EFFORT must override even an iModel with an effort kwarg, got {result!r}"
    )


def test_module_invariant_sets_are_disjoint():
    """PROVIDERS_NO_EFFORT and PROVIDER_EFFORT_KWARG must be disjoint (re-checked for a readable failure message)."""
    from lionhub.orchestration.spawn import PROVIDER_EFFORT_KWARG, PROVIDERS_NO_EFFORT

    overlap = PROVIDERS_NO_EFFORT & PROVIDER_EFFORT_KWARG.keys()
    assert not overlap, (
        f"Provider(s) {overlap!r} appear in both PROVIDERS_NO_EFFORT and "
        f"PROVIDER_EFFORT_KWARG — this is a classification conflict"
    )


def test_module_invariant_three_way_disjoint_including_effort_via_model_name():
    """PROVIDERS_NO_EFFORT, PROVIDER_EFFORT_KWARG, and PROVIDERS_EFFORT_VIA_MODEL_NAME
    must be pairwise disjoint (providers.py raises RuntimeError at import time if
    not; this re-checks for a readable failure message at the test layer)."""
    from lionhub.orchestration.spawn import (
        PROVIDER_EFFORT_KWARG,
        PROVIDERS_EFFORT_VIA_MODEL_NAME,
        PROVIDERS_NO_EFFORT,
    )

    assert not (PROVIDERS_NO_EFFORT & PROVIDER_EFFORT_KWARG.keys())
    assert not (PROVIDERS_NO_EFFORT & PROVIDERS_EFFORT_VIA_MODEL_NAME)
    assert not (PROVIDER_EFFORT_KWARG.keys() & PROVIDERS_EFFORT_VIA_MODEL_NAME)


# gemini-code / agy effort folding
# agy (Antigravity CLI) has no effort flag/kwarg — --effort must fold into
# the resolved --model name suffix instead (see resolve_agy_model). These
# cover the CLI-integration layer (build_chat_model / resolve_persisted_effort);
# tests/providers/google/gemini_code/test_ndjson_mapping.py covers
# resolve_agy_model itself directly.


def test_gemini_code_no_longer_in_no_effort_but_bare_gemini_still_is():
    """The four agy-backed aliases moved out of PROVIDERS_NO_EFFORT into
    PROVIDERS_EFFORT_VIA_MODEL_NAME; bare 'gemini' (the API provider) stays."""
    from lionhub.orchestration.spawn import PROVIDERS_EFFORT_VIA_MODEL_NAME, PROVIDERS_NO_EFFORT

    for alias in ("gemini_code", "gemini-code", "gemini_cli", "gemini-cli"):
        assert alias not in PROVIDERS_NO_EFFORT
        assert alias in PROVIDERS_EFFORT_VIA_MODEL_NAME
    assert "gemini" in PROVIDERS_NO_EFFORT
    assert "gemini" not in PROVIDERS_EFFORT_VIA_MODEL_NAME


def test_build_chat_model_folds_effort_into_gemini_code_model_name():
    """--effort high for gemini-code folds into the agy model-name suffix
    (agy has no effort kwarg) instead of being silently dropped."""
    from lionhub.orchestration.spawn import build_chat_model

    chat_model = build_chat_model(
        "gemini-code", "gemini-3.5-flash", False, False, None, "high", False
    )
    assert isinstance(chat_model, str), f"expected bare spec string, got {type(chat_model)}"
    assert chat_model == "gemini-code/Gemini 3.5 Flash (High)"


def test_build_chat_model_folds_max_effort_to_high_for_gemini_code():
    """--effort max clamps to agy's High tier (agy has no 'max')."""
    from lionhub.orchestration.spawn import build_chat_model

    chat_model = build_chat_model(
        "gemini-code", "gemini-3.5-flash", False, False, None, "max", False
    )
    assert chat_model == "gemini-code/Gemini 3.5 Flash (High)"


def test_build_chat_model_folds_medium_effort_to_high_for_gemini_pro():
    """Gemini 3.1 Pro has no Medium tier — medium clamps to High."""
    from lionhub.orchestration.spawn import build_chat_model

    chat_model = build_chat_model(
        "gemini-code", "gemini-3.1-pro", False, False, None, "medium", False
    )
    assert chat_model == "gemini-code/Gemini 3.1 Pro (High)"


def test_build_chat_model_explicit_qualified_model_wins_over_effort():
    """An explicit (...)-qualified model name is already a concrete agy
    display name — it wins over --effort rather than being reinterpreted."""
    from lionhub.orchestration.spawn import build_chat_model

    chat_model = build_chat_model(
        "gemini-code", "Gemini 3.5 Flash (Low)", False, False, None, "high", False
    )
    assert chat_model == "gemini-code/Gemini 3.5 Flash (Low)"


def test_build_chat_model_no_effort_leaves_gemini_model_unresolved():
    """No --effort given: build_chat_model does not eagerly resolve through
    resolve_agy_model (unchanged from pre-effort-folding behavior) — the bare
    spec passes through and is resolved lazily in GeminiCodeRequest.as_cmd_args()."""
    from lionhub.orchestration.spawn import build_chat_model

    chat_model = build_chat_model(
        "gemini-code", "gemini-3.5-flash", False, False, None, None, False
    )
    assert chat_model == "gemini-code/gemini-3.5-flash"


def test_resolve_persisted_effort_gemini_code_keeps_requested_effort():
    """Unlike bare 'gemini', gemini-code now persists the requested effort
    instead of forcing None — it consumes effort via model-name resolution,
    not a PROVIDER_EFFORT_KWARG entry (there still isn't one for gemini-code)."""
    from lionhub.orchestration.spawn import (
        PROVIDER_EFFORT_KWARG,
        build_chat_model,
        resolve_persisted_effort,
    )

    provider = "gemini-code"
    assert provider not in PROVIDER_EFFORT_KWARG

    chat_model = build_chat_model(provider, "gemini-3.5-flash", False, False, None, "high", False)
    assert isinstance(chat_model, str)

    result = resolve_persisted_effort(provider, chat_model, "high")
    assert result == "high", f"expected requested effort to persist for gemini-code, got {result!r}"


# mixed-case --effort on effort-via-model-name paths
# All clamp tables (_clamp_codex_effort, _clamp_claude_effort,
# _GEMINI_EFFORT_CLAMP) are lowercase-keyed. A mixed-case --effort silently
# misclamps instead of raising (worst on gemini: "High" -> "Medium" fallback).


def test_normalize_effort_lowercases_and_passes_through_none():
    from lionagi.service.providers import normalize_effort

    assert normalize_effort("High") == "high"
    assert normalize_effort("XHIGH") == "xhigh"
    assert normalize_effort("low") == "low"
    assert normalize_effort(None) is None


def test_build_chat_model_mixed_case_effort_folds_correct_gemini_tier():
    """--effort High (capitalized) must fold to the High agy tier, not
    silently misclamp to Medium via a lowercase-keyed dict miss."""
    from lionhub.orchestration.spawn import build_chat_model

    chat_model = build_chat_model(
        "gemini-code", "gemini-3.5-flash", False, False, None, "High", False
    )
    assert chat_model == "gemini-code/Gemini 3.5 Flash (High)", (
        f"mixed-case --effort must not misclamp, got {chat_model!r}"
    )


def test_build_chat_model_mixed_case_effort_matches_lowercase_equivalent():
    from lionhub.orchestration.spawn import build_chat_model

    mixed = build_chat_model("gemini-code", "gemini-3.5-flash", False, False, None, "HIGH", False)
    lower = build_chat_model("gemini-code", "gemini-3.5-flash", False, False, None, "high", False)
    assert mixed == lower


def test_build_imodel_from_spec_mixed_case_max_clamps_codex_to_xhigh(monkeypatch):
    """--effort Max (mixed case) must still clamp to xhigh for codex, not
    pass through raw as "Max"."""
    import lionhub.orchestration.spawn as pmod
    from lionagi.testing import IModelKwargCaptor

    captor = IModelKwargCaptor.fresh()
    monkeypatch.setattr(pmod, "iModel", captor)

    build_imodel_from_spec("codex/gpt-5.4", effort_override="Max")

    assert captor.captures[0].get("reasoning_effort") == "xhigh"


def test_build_imodel_from_spec_mixed_case_xhigh_clamps_claude_to_high(monkeypatch):
    """--effort XHigh on a Claude model with no xhigh tier must clamp to
    'high', matching the lowercase 'xhigh' behavior (case must not bypass the
    clamp). This older Sonnet release has no xhigh tier."""
    import lionhub.orchestration.spawn as pmod
    from lionagi.testing import IModelKwargCaptor

    captor = IModelKwargCaptor.fresh()
    monkeypatch.setattr(pmod, "iModel", captor)

    build_imodel_from_spec("claude/claude-sonnet-4-6", effort_override="XHigh")

    assert captor.captures[0].get("effort") == "high"


# model-dependent codex effort ceilings
# Codex effort support varies by model: the gpt-5.6 family accepts max
# (sol/terra also ultra), the GPT-6 line (Astra, 6.1 Sol, 6.1 Terra, Sol,
# Luna) tops out at max, and every earlier model tops out at xhigh. The clamp
# must key on the target model, and unrecognized (future) models must pass
# through rather than silently degrade.


@pytest.mark.parametrize(
    ("model", "effort", "expected"),
    [
        ("gpt-5.6-sol", "max", "max"),
        ("gpt-5.6-sol", "ultra", "ultra"),
        ("gpt-5.6-terra", "max", "max"),
        ("gpt-5.6-terra", "ultra", "ultra"),
        ("gpt-6.1-sol", "max", "max"),
        ("gpt-6.1-sol", "ultra", "max"),
        ("gpt-6.1-terra", "max", "max"),
        ("gpt-6.1-terra", "ultra", "max"),
        ("gpt-6-astra", "max", "max"),
        ("gpt-6-astra", "ultra", "max"),
        ("gpt-6-sol", "max", "max"),
        ("gpt-6-sol", "ultra", "max"),
        ("gpt-6-luna", "max", "max"),
        ("gpt-6-luna", "ultra", "max"),
        ("gpt-5.6-luna", "max", "max"),
        ("gpt-5.6-luna", "ultra", "max"),
        ("gpt-5.5", "max", "xhigh"),
        ("gpt-5.5", "ultra", "xhigh"),
        ("gpt-5.4", "max", "xhigh"),
        ("gpt-5.4", "ultra", "xhigh"),
        ("gpt-5.4-mini", "max", "xhigh"),
        ("gpt-5.4-mini", "ultra", "xhigh"),
        ("gpt-5.3-codex", "max", "xhigh"),
        ("gpt-5.3-codex", "ultra", "xhigh"),
        ("gpt-5.3-codex-spark", "max", "xhigh"),
        ("gpt-5.3-codex-spark", "ultra", "xhigh"),
        ("codex-auto-review", "max", "xhigh"),
        ("codex-auto-review", "ultra", "xhigh"),
        ("gpt-5.7-future", "max", "max"),
        ("gpt-5.7-future", "ultra", "ultra"),
        ("gpt-5.6-sol", "high", "high"),
        (None, "max", "max"),
    ],
)
def test_clamp_codex_effort_is_model_aware(model, effort, expected):
    from lionhub.providers.model_spec import _clamp_codex_effort

    assert _clamp_codex_effort(effort, model) == expected


@pytest.mark.parametrize("effort", [5, ["max"]], ids=["int", "list"])
def test_clamp_codex_effort_leaves_a_non_string_for_validation(effort):
    from lionhub.providers.model_spec import _clamp_codex_effort

    assert _clamp_codex_effort(effort, "gpt-5.3-codex-spark") is effort


def test_codex_code_request_clamps_effort_when_model_kwarg_omitted():
    """CodexCodeRequest(reasoning_effort="max") with no explicit model= kwarg
    must clamp against the field's own default model, matching the result of
    passing that same default explicitly. Pydantic v2 `mode="before"`
    validators only see keys the caller actually supplied — omitting `model`
    must not silently skip the clamp for the request that will actually be
    sent against the default model."""
    from lionhub.providers.openai.codex import CodexCodeRequest

    omitted = CodexCodeRequest(prompt="hello", reasoning_effort="max")
    explicit_default = CodexCodeRequest(
        prompt="hello", reasoning_effort="max", model="gpt-5.3-codex"
    )

    assert omitted.model == "gpt-5.3-codex"
    assert omitted.reasoning_effort == explicit_default.reasoning_effort
    assert omitted.reasoning_effort == "xhigh"


def test_build_imodel_from_spec_codex_sol_keeps_max(monkeypatch):
    """gpt-5.6-sol supports max natively — no clamp to xhigh."""
    import lionhub.orchestration.spawn as pmod
    from lionagi.testing import IModelKwargCaptor

    captor = IModelKwargCaptor.fresh()
    monkeypatch.setattr(pmod, "iModel", captor)

    build_imodel_from_spec("codex/gpt-5.6-sol", effort_override="max")

    assert captor.captures[0].get("reasoning_effort") == "max"


def test_build_imodel_from_spec_codex_sol_ultra_suffix_parses_and_passes(monkeypatch):
    """The -ultra effort suffix parses off the spec and reaches codex intact
    on a model that supports it."""
    import lionhub.orchestration.spawn as pmod
    from lionagi.testing import IModelKwargCaptor

    captor = IModelKwargCaptor.fresh()
    monkeypatch.setattr(pmod, "iModel", captor)

    build_imodel_from_spec("codex/gpt-5.6-sol-ultra")

    assert captor.captures[0].get("reasoning_effort") == "ultra"


def test_build_imodel_from_spec_codex_old_model_clamps_ultra(monkeypatch):
    """A model without max/ultra support clamps both down to xhigh."""
    import lionhub.orchestration.spawn as pmod
    from lionagi.testing import IModelKwargCaptor

    captor = IModelKwargCaptor.fresh()
    monkeypatch.setattr(pmod, "iModel", captor)

    build_imodel_from_spec("codex/gpt-5.5", effort_override="ultra")

    assert captor.captures[0].get("reasoning_effort") == "xhigh"


def test_claude_ultra_clamps_to_max(monkeypatch):
    """Claude has no ultra tier: ultra clamps to max for every model."""
    from lionhub.providers.model_spec import _clamp_claude_effort

    assert _clamp_claude_effort("ultra", "claude-opus-4-7") == "max"
    assert _clamp_claude_effort("ultra", "claude-sonnet-5") == "max"


def test_gemini_ultra_folds_to_high():
    """agy has no ultra tier: ultra folds onto the High model suffix."""
    from lionhub.orchestration.spawn import build_chat_model

    chat_model = build_chat_model(
        "gemini-code", "gemini-3.5-flash", False, False, None, "ultra", False
    )
    assert isinstance(chat_model, str)
    assert "High" in chat_model


def test_find_lionagi_dirs_reruns_git_probe_every_call(monkeypatch, tmp_path):
    """No memoization: each call re-invokes the git-root probe."""
    import lionagi._paths as paths

    calls: list = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    monkeypatch.setattr(paths, "_find_git_root", lambda cwd: calls.append(cwd) or None)

    first = paths.find_lionagi_dirs()
    second = paths.find_lionagi_dirs()

    assert first == second
    assert calls == [tmp_path, tmp_path]


def test_slash_profile_miss_skips_directory_scan(monkeypatch, tmp_path):
    """A slash-token miss must not trigger the list_agents() directory scan (still expensive),
    but must still populate the Available listing from the already-computed plugin profiles."""
    import lionhub.orchestration.spawn as providers

    find_calls: list = []
    monkeypatch.setattr(
        providers,
        "_find_lionagi_dirs",
        lambda: find_calls.append(True) or [tmp_path / ".lionagi"],
    )
    monkeypatch.setattr(providers, "_resolve_plugin_profile_path", lambda _name: None)
    monkeypatch.setattr(providers, "_plugin_agent_profiles", lambda: {})
    monkeypatch.setattr(
        providers,
        "list_agents",
        lambda: pytest.fail("slash-token misses must not scan profiles for an Available listing"),
    )

    with pytest.raises(FileNotFoundError, match="Agent profile 'openai/gpt-4o' not found"):
        providers.load_agent_profile("openai/gpt-4o")

    assert find_calls == [True]


def test_slash_profile_miss_includes_available_plugin_profiles(monkeypatch, tmp_path):
    """A typo'd '<plugin>/<name>' token still gets an 'Available:' hint listing the
    resolvable plugin-namespaced profiles, without paying for a directory scan."""
    import lionhub.orchestration.spawn as providers

    monkeypatch.setattr(providers, "_find_lionagi_dirs", lambda: [tmp_path / ".lionagi"])
    monkeypatch.setattr(providers, "_resolve_plugin_profile_path", lambda _name: None)
    monkeypatch.setattr(
        providers,
        "_plugin_agent_profiles",
        lambda: {"myplugin/reviewer": ("myplugin", tmp_path / "reviewer.md")},
    )
    monkeypatch.setattr(
        providers,
        "list_agents",
        lambda: pytest.fail("slash-token misses must not scan profiles for an Available listing"),
    )

    with pytest.raises(FileNotFoundError) as exc_info:
        providers.load_agent_profile("myplugin/reviewr")

    message = str(exc_info.value)
    assert "Agent profile 'myplugin/reviewr' not found" in message
    assert "Available: myplugin/reviewer" in message


# Vendor model ids are not lionagi specs
# The trailing-effort convention belongs to lionagi's own provider/model-effort
# grammar. A model id borrowed whole from another vendor's catalogue — reached
# through a codex config profile naming its own model_provider — ends in
# whatever that vendor chose, and a trailing word that happens to spell an
# effort level is part of the id.


def test_parse_model_spec_keeps_a_trailing_effort_word_in_a_namespaced_vendor_id():
    ms = parse_model_spec("codex/qwen/qwen3.8-max")

    assert ms.model == "codex/qwen/qwen3.8-max"
    assert ms.effort is None


def test_parse_model_spec_still_splits_a_plain_model_name():
    """The must-split arm. Deleting the split entirely would satisfy the test
    above and quietly drop effort routing for every ordinary spec."""
    ms = parse_model_spec("codex/gpt-5.4-max")

    assert ms.model == "codex/gpt-5.4"
    assert ms.effort == "max"


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_profile_frontmatter_examples_in_fences_are_silent(monkeypatch, fence):
    from lionhub.orchestration.spawn import _parse_profile

    warnings = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", warnings.append)
    text = f"Example profile:\n{fence}yaml\n---\ncontain_user_settings: true\n---\n{fence}\nEnd."

    profile = _parse_profile("example", text)

    assert profile.contain_user_settings is False
    assert profile.raw_body == text
    assert warnings == []


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_profile_real_block_after_a_longer_matching_fence_is_refused(fence):
    from lionagi._errors import ConfigurationError
    from lionhub.orchestration.spawn import _parse_profile

    text = (
        f"Example profile:\n{fence}yaml\n---\ncontain_user_settings: true\n---\n"
        f"{fence}{fence[0]}\n---\ncontain_user_settings: true\n---\nBody."
    )

    with pytest.raises(ConfigurationError, match="block on line 7 .*move the block to the top"):
        _parse_profile("example", text)


@pytest.mark.parametrize("opening,closing", [("```", ""), ("````", "```"), ("~~~", "```")])
def test_profile_unclosed_or_mismatched_fence_keeps_examples_silent(monkeypatch, opening, closing):
    from lionhub.orchestration.spawn import _parse_profile

    warnings = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", warnings.append)
    text = (
        f"Example profile:\n{opening}yaml\n---\ncontain_user_settings: true\n---\n"
        f"{closing}\n---\ncontain_user_settings: true\n---"
    )

    profile = _parse_profile("example", text)

    assert profile.contain_user_settings is False
    assert warnings == []


@pytest.mark.parametrize(
    "prose", ["Use ```yaml inline.", "Use ~~~yaml inline.", "```yaml``` is inline."]
)
def test_profile_inline_fence_text_does_not_hide_a_real_block(prose):
    from lionagi._errors import ConfigurationError
    from lionhub.orchestration.spawn import _parse_profile

    with pytest.raises(ConfigurationError, match="block on line 2 .*move the block to the top"):
        _parse_profile("example", prose + "\n---\ncontain_user_settings: true\n---\nBody.")


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("example", ["mcp:\n  search: {}", "contain_user_settings: true"])
def test_profile_fenced_example_between_two_rules_is_prompt_text(monkeypatch, fence, example):
    from lionhub.orchestration.spawn import _parse_profile

    warnings = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", warnings.append)
    text = f"Help.\n\n---\n\nExample:\n\n{fence}yaml\n{example}\n{fence}\n\n---\n\nMore text."

    profile = _parse_profile("example", text)

    assert profile.contain_user_settings is False
    assert profile.raw_body == text
    assert warnings == []


def test_profile_fence_in_a_span_does_not_hide_a_flag_line_beside_it():
    from lionagi._errors import ConfigurationError
    from lionhub.orchestration.spawn import _parse_profile

    text = "Help.\n\n---\n```\nx\n```\ncontain_user_settings: true\n---\nBody."

    with pytest.raises(ConfigurationError, match="block on line 3 .*move the block to the top"):
        _parse_profile("example", text)


def test_profile_span_with_a_calendar_invalid_date_loads_as_prompt(monkeypatch):
    from lionhub.orchestration.spawn import _parse_profile

    warnings = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", warnings.append)
    text = "Help.\n\n---\n\nDeadline: 2026-02-30\n\n---\n\nMore text."

    profile = _parse_profile("example", text)

    assert profile.contain_user_settings is False
    assert profile.raw_body == text
    assert warnings == []


@pytest.mark.parametrize("value", [True, False])
def test_profile_actual_frontmatter_keeps_its_containment_flag(monkeypatch, value):
    from lionhub.orchestration.spawn import _parse_profile

    warnings = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", warnings.append)

    profile = _parse_profile(
        "actual", f"---\ncontain_user_settings: {str(value).lower()}\n---\nBody."
    )

    assert profile.contain_user_settings is value
    assert profile.raw_body == "Body."
    assert warnings == []
