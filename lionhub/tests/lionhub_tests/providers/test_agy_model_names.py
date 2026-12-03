# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""An Antigravity CLI model name lionagi does not recognise reaches the CLI as written.

A typo or a model newer than this release must never be swapped for a default model: the
CLI's own validation then names the bad value instead of a run going to another model.
"""

from __future__ import annotations

import pytest

from lionhub.providers.google._agy_models import _AGY_MODELS, resolve_agy_model


@pytest.mark.parametrize("name", ["gemini-9-made-up", "gemini-7-pro", "Gemini 9 Imaginary (High)"])
@pytest.mark.parametrize("effort", [None, "high"])
def test_an_unrecognised_name_is_passed_through_unchanged(name, effort):
    assert resolve_agy_model(name, effort=effort) == name


def test_every_exact_display_name_resolves_to_itself():
    assert _AGY_MODELS, "no display names to check; this test would prove nothing"
    for name in _AGY_MODELS:
        assert resolve_agy_model(name) == name
