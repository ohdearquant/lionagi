# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""An Antigravity CLI model name lionagi does not recognise reaches the CLI as written.

A typo or a model newer than this release must never be swapped for a default model: the
CLI's own validation then names the bad value instead of a run going to another model.
"""

from __future__ import annotations

import pytest

from lionhub.providers.google._agy_models import (
    _AGY_MODELS,
    _FAMILY_TIERS,
    agy_serves_effort,
    resolve_agy_model,
)
from lionhub.providers.model_spec import _GEMINI_EFFORT_TIERS


@pytest.mark.parametrize("name", ["gemini-9-made-up", "gemini-7-pro", "Gemini 9 Imaginary (High)"])
@pytest.mark.parametrize("effort", [None, "high"])
def test_an_unrecognised_name_is_passed_through_unchanged(name, effort):
    assert resolve_agy_model(name, effort=effort) == name


def test_every_exact_display_name_resolves_to_itself():
    assert _AGY_MODELS, "no display names to check; this test would prove nothing"
    for name in _AGY_MODELS:
        assert resolve_agy_model(name) == name


@pytest.mark.parametrize(
    ("model", "effort", "served"),
    [
        ("gemini-4-neon", "xhigh", True),
        ("Gemini Neon (Low)", "xhigh", True),
        ("Gemini 4 Neon (High)", "xhigh", True),
        ("gemini-4-carbon", "xhigh", False),
        ("gemini-4-carbon", "high", True),
        ("Gemini Carbon (Low)", " XHigh ", False),
        ("gemini-helium", "max", True),
        ("claude-opus-5-5", "ultra", False),
        ("Orchestrator (Neon)", "high", False),
        ("gemini-pro-orchestrator", "low", False),
        ("gemini-9-made-up", "high", False),
        (None, "xhigh", True),
    ],
)
def test_agy_serves_effort_reads_the_family_tiers(model, effort, served):
    assert agy_serves_effort(model, effort) is served


def test_agy_serves_effort_agrees_with_the_tier_the_request_carries():
    """For every family and every effort the table names, the effort is served exactly
    when the display name the request resolves to carries that effort's first tier."""
    checked = 0
    for family, tiers in _FAMILY_TIERS.items():
        name = f"{family} ({tiers[0]})"
        for effort, preferred in _GEMINI_EFFORT_TIERS.items():
            sent = resolve_agy_model(name, effort, reapply_effort=True)
            assert agy_serves_effort(name, effort) is (sent == f"{family} ({preferred[0]})"), (
                name,
                effort,
                sent,
            )
            checked += 1
    assert checked >= len(_FAMILY_TIERS) * 4, "the walk must cover every family"
