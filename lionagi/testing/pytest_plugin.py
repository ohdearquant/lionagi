# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""pytest fixtures bundled with ``lionagi.testing`` (see docs/api/testing.md)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from ._backend import ScriptPlayer
from ._branch import TestBranch


@pytest.fixture
def scripted_branch_factory() -> Callable[..., Any]:
    """Factory: build a scripted branch from a list of response dicts."""

    def _make(responses: list[dict[str, Any]], **kwargs: Any):
        return TestBranch.from_responses(responses, **kwargs)

    return _make


@pytest.fixture
def scripted_branch(scripted_branch_factory):
    """Default scripted branch with a single canned text response."""
    return scripted_branch_factory([{"type": "text", "content": "mocked doc response"}])


@pytest.fixture
def scripted_endpoint_for(scripted_branch_factory) -> Callable[..., ScriptPlayer]:
    """Factory: return the script a branch built by this fixture plays, for
    tests that care about call inspection more than the branch itself."""

    def _make(responses: list[dict[str, Any]], **kwargs: Any) -> ScriptPlayer:
        branch = scripted_branch_factory(responses, **kwargs)
        return TestBranch.scripted(branch)

    return _make


__all__ = ()  # nothing to export — pytest auto-collects fixtures
