# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""pytest fixtures bundled with ``lionagi.testing`` (see docs/reference/testing-state-session.md)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from ._backend import ScriptPlayer
from ._branch import TestBranch
from .helpers import AsyncTestHelpers, TestDataHelpers, ValidationHelpers
from .loaders import TestDataLoader

# ─────────────────────────── helper-class fixtures ────────────────────────


@pytest.fixture
def async_helpers() -> type[AsyncTestHelpers]:
    return AsyncTestHelpers


@pytest.fixture
def validation_helpers() -> type[ValidationHelpers]:
    return ValidationHelpers


@pytest.fixture
def test_data_helpers() -> type[TestDataHelpers]:
    return TestDataHelpers


@pytest.fixture
def test_data_loader() -> TestDataLoader:
    return TestDataLoader()


# ─────────────────────────── data fixtures ────────────────────────────────


@pytest.fixture
def sample_conversation_data(test_data_loader: TestDataLoader) -> dict[str, Any]:
    return test_data_loader.get_conversation_data("basic_chat")


@pytest.fixture
def sample_api_responses(test_data_loader: TestDataLoader) -> dict[str, Any]:
    return test_data_loader.load_json("api_responses")


@pytest.fixture
def sample_error_scenarios(test_data_loader: TestDataLoader) -> dict[str, Any]:
    return test_data_loader.load_json("error_scenarios")


@pytest.fixture
def test_messages(test_data_helpers):
    return test_data_helpers.create_test_messages()


@pytest.fixture
def test_payload(test_data_helpers):
    return test_data_helpers.create_test_payload()


# ─────────────────────────── scripted branches ────────────────────────────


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


# ─────────────────────────── perf bookkeeping ─────────────────────────────


@pytest.fixture(scope="session")
def performance_benchmark():
    """Session-scoped benchmark recorder used by perf-tagged tests."""
    benchmarks: dict[str, dict[str, float | None]] = {}

    def record_benchmark(test_name: str, duration: float, memory_usage: float | None = None):
        benchmarks[test_name] = {"duration": duration, "memory_usage": memory_usage}

    def get_benchmarks():
        return benchmarks.copy()

    class BenchmarkRecorder:
        def record(self, test_name: str, duration: float, memory_usage: float | None = None):
            record_benchmark(test_name, duration, memory_usage)

        def get_all(self):
            return get_benchmarks()

    return BenchmarkRecorder()


__all__ = ()  # nothing to export — pytest auto-collects fixtures
