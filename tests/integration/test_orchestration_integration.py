# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Cancellation helpers used outside a running event loop."""

from __future__ import annotations

import asyncio
import inspect


def test_cancelled_exc_safe_outside_loop():
    """cancelled_exc_classes() must not raise when called from a sync context (no running event loop)."""
    from lionagi.ln.concurrency.errors import cancelled_exc_classes

    result = cancelled_exc_classes()

    assert isinstance(result, tuple)
    assert len(result) >= 1
    # asyncio.CancelledError must always be in the tuple (the safe baseline)
    assert asyncio.CancelledError in result


def test_is_cancelled_works_with_cancelled_error():
    """is_cancelled() must recognise asyncio.CancelledError outside a loop."""
    from lionagi.ln.concurrency.errors import is_cancelled

    exc = asyncio.CancelledError()
    assert is_cancelled(exc) is True


def test_is_cancelled_false_for_non_cancel():
    """is_cancelled() must return False for non-cancellation exceptions."""
    from lionagi.ln.concurrency.errors import is_cancelled

    assert is_cancelled(ValueError("not a cancel")) is False
    assert is_cancelled(RuntimeError()) is False


async def test_cancelled_exc_cache_populated_after_explicit_cache():
    """cache_cancelled_exc_class() inside an event loop populates the module cache."""
    from lionagi.ln.concurrency import errors as _err_mod
    from lionagi.ln.concurrency.errors import cache_cancelled_exc_class, cancelled_exc_classes

    # Reset module-level cache to simulate first call
    original = _err_mod._CANCELLED_EXC_CLASS
    _err_mod._CANCELLED_EXC_CLASS = None
    try:
        # Must be called from inside an event loop
        cache_cancelled_exc_class()
        result = cancelled_exc_classes()
        assert isinstance(result, tuple)
        assert len(result) >= 1
        assert asyncio.CancelledError in result
    finally:
        # Restore original state
        _err_mod._CANCELLED_EXC_CLASS = original


def test_flow_aggregation_wait_reads_metadata():
    """DependencyAwareExecutor._wait_for_dependencies reads aggregation_sources
    from operation.metadata (not operation.parameters).

    If the executor read from parameters, it would find nothing (since
    build_fanout_graph stores them in metadata) and skip the aggregation wait,
    causing the synthesis to fire before workers complete.
    """
    from lionagi.operations.flow import DependencyAwareExecutor

    # Inspect the source of _wait_for_dependencies
    source = inspect.getsource(DependencyAwareExecutor._wait_for_dependencies)

    # Must reference operation.metadata.get("aggregation_sources")
    # (not operation.parameters.get or parameters["aggregation_sources"])
    assert (
        'metadata.get("aggregation_sources"' in source
        or "metadata.get('aggregation_sources'" in source
    ), (
        "_wait_for_dependencies must read aggregation_sources from operation.metadata, "
        "not operation.parameters"
    )

    # Must NOT read aggregation_sources from parameters
    # (a false positive would be parameters having the key — already caught by test 3)
    assert 'parameters.get("aggregation_sources"' not in source, (
        "_wait_for_dependencies must not read aggregation_sources from operation.parameters"
    )
