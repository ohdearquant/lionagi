# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The Claude effort clamp changes one word and nothing else: ``ultra`` is not
a Claude tier, so it is sent as ``max``. Every other effort goes to the provider
as the caller wrote it, whatever the model. A model too old for a tier, or one
newer than this release, is the provider's to accept or refuse; the clamp never
lowers a tier because the model is missing from a list."""

from __future__ import annotations

import pytest

from lionhub.providers.model_spec import (
    _clamp_claude_api_effort,
    _clamp_claude_effort,
    _normalize_model,
)

# Every spelling callers pass for a Claude model with a documented xhigh tier.
# Callers pass the bare
# alias, the claude- prefixed id, or a provider-qualified spec, and the clamp
# has to answer the same way for all three.
XHIGH_IDENTIFIERS = [
    "opus",
    "opus-4-7",
    "claude-opus-4-7",
    "opus-4-8",
    "claude-opus-4-8",
    "opus-5",
    "claude-opus-5",
    "claude/claude-opus-5",
    "claude_code/opus",
    "opus-5-5",
    "claude-opus-5-5",
    "claude/claude-opus-5-5",
    "sonnet",
    "sonnet-5",
    "claude-sonnet-5",
    "sonnet-5-5",
    "claude-sonnet-5-5",
    "claude/claude-sonnet-5-5",
    "haiku",
    "haiku-5-5",
    "claude-haiku-5-5",
    "fable",
    "fable-5",
    "claude-fable-5",
    "fable-5-1",
    "claude-fable-5-1",
    "claude/claude-fable-5-1",
    "mythos",
    "mythos-5-1",
    "claude-mythos-5-1",
    "claude/claude-mythos-5-1",
]

# Older Claude models without a documented xhigh tier, and a name no release of
# this package has listed. The provider answers for these, not the clamp.
NON_XHIGH_CLAUDE_MODELS = [
    "claude-sonnet-4-6",
    "claude/claude-sonnet-4-6",
    "claude-haiku-4-5",
    "claude-opus-9-9",
]


@pytest.mark.parametrize("model", XHIGH_IDENTIFIERS)
def test_documented_models_keep_xhigh(model):
    assert _clamp_claude_effort("xhigh", model) == "xhigh"


@pytest.mark.parametrize("model", NON_XHIGH_CLAUDE_MODELS)
def test_xhigh_goes_to_the_provider_as_written_on_any_model(model):
    assert _clamp_claude_effort("xhigh", model) == "xhigh"


@pytest.mark.parametrize("model", XHIGH_IDENTIFIERS + NON_XHIGH_CLAUDE_MODELS)
def test_max_is_a_real_claude_tier_and_is_never_clamped(model):
    """Claude has max on every model, so the clamp must leave it alone. It is
    the tier above xhigh, so a table that gates xhigh must not be read as
    gating max as well."""
    assert _clamp_claude_effort("max", model) == "max"


@pytest.mark.parametrize("model", XHIGH_IDENTIFIERS + NON_XHIGH_CLAUDE_MODELS)
def test_ultra_is_not_a_claude_tier_and_becomes_max(model):
    assert _clamp_claude_effort("ultra", model) == "max"


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
@pytest.mark.parametrize("model", ["opus", "claude-opus-5", "claude-sonnet-5"])
def test_ordinary_tiers_pass_through_untouched(effort, model):
    assert _clamp_claude_effort(effort, model) == effort


# The Messages API route has no CLI to answer for a level, so an inherited xhigh is
# sent as high to the models anthropic/models.yaml lists under no_xhigh_effort.
@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-4-6",
        "anthropic/claude-sonnet-4-6",
        "claude-sonnet-4-5-20250929",
        "CLAUDE-HAIKU-4-5",
        "claude-opus-4-6",
    ],
)
def test_the_api_route_sends_xhigh_as_high_to_a_listed_model(model):
    assert _clamp_claude_api_effort("xhigh", model) == "high"


# A model the list does not name, including one whose name only begins with a
# listed name's characters, is sent xhigh as asked.
@pytest.mark.parametrize(
    "model",
    ["claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-9-9", "claude-sonnet-4-60"],
)
def test_the_api_route_sends_xhigh_to_a_model_the_list_does_not_name(model):
    assert _clamp_claude_api_effort("xhigh", model) == "xhigh"


@pytest.mark.parametrize(
    ("effort", "expected"),
    [("max", "max"), ("ultra", "max"), ("high", "high"), ("low", "low")],
)
def test_the_api_route_changes_no_other_level_on_a_listed_model(effort, expected):
    assert _clamp_claude_api_effort(effort, "claude-sonnet-4-6") == expected


@pytest.mark.parametrize("provider", ["claude", "claude_code"])
def test_a_bare_mythos_id_under_a_claude_provider_gets_the_claude_prefix(provider):
    assert _normalize_model("mythos-5-1", provider) == "claude-mythos-5-1"
