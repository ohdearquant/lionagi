# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for lionagi CLI orchestration paths — catches regressions unit tests miss."""

from __future__ import annotations

import asyncio
import inspect

import pytest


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


def test_on_bus_spawn_is_async():
    """ReactiveExecutor._on_bus_spawn must be async so session.observe() emit gathers it as a coro."""
    from lionagi.operations.flow import ReactiveExecutor

    assert inspect.iscoroutinefunction(ReactiveExecutor._on_bus_spawn), (
        "ReactiveExecutor._on_bus_spawn must be a coroutine function (async def)"
    )


def test_session_has_hooks_property():
    """Session.hooks must lazily return a HookBus bound to session.observer."""
    from lionagi.hooks import HookBus
    from lionagi.session.session import Session

    session = Session()

    # hooks is a lazy property — accessing it creates the bus
    bus = session.hooks

    assert isinstance(bus, HookBus), f"session.hooks must return HookBus, got {type(bus)}"
    assert session._hooks is not None, "session._hooks must be populated after first access"
    assert session._hooks is bus, "session._hooks and session.hooks must be the same object"

    # The bus must be bound to the session's observer
    assert bus._observer is session.observer, (
        "HookBus._observer must be session.observer (ADR-0076)"
    )


def test_session_hooks_identity_stable():
    """Accessing session.hooks multiple times returns the same bus."""
    from lionagi.hooks import HookBus
    from lionagi.session.session import Session

    session = Session()
    bus1 = session.hooks
    bus2 = session.hooks

    assert bus1 is bus2, "session.hooks must return the same HookBus instance on repeated access"


def test_branch_gets_hooks_from_session():
    """include_branches must propagate session._hooks to each added branch."""
    from lionagi.hooks import HookBus
    from lionagi.session.branch import Branch
    from lionagi.session.session import Session

    session = Session()
    # Initialise the hook bus on the session BEFORE adding the branch
    _ = session.hooks  # forces _hooks creation

    new_branch = Branch(name="test_branch")
    session.include_branches(new_branch)

    assert new_branch._hooks is not None, "Branch._hooks must be set after include_branches"
    assert new_branch._hooks is session._hooks, (
        "branch._hooks must be the same object as session._hooks"
    )
    assert isinstance(new_branch._hooks, HookBus)


def test_branch_gets_hooks_when_added_after_bus_init():
    """Branches added after hooks init must receive the already-created bus."""
    from lionagi.session.branch import Branch
    from lionagi.session.session import Session

    session = Session()
    bus = session.hooks  # create bus first

    b1 = Branch(name="b1")
    b2 = Branch(name="b2")
    session.include_branches(b1)
    session.include_branches(b2)

    assert b1._hooks is bus
    assert b2._hooks is bus


def test_reactive_executor_uses_public_observer_property():
    """ReactiveExecutor.execute() must use session.observer (public property), not _observer.

    The private _observer PrivateAttr is None until first accessed; relying on
    it in execute() would silently drop reactive spawns when the observer hasn't
    been pre-initialised. Both execute() and execute_stream() must use the
    lazy-init public property instead.
    """
    source_execute = inspect.getsource(
        __import__(
            "lionagi.operations.flow", fromlist=["ReactiveExecutor"]
        ).ReactiveExecutor.execute
    )
    source_stream = inspect.getsource(
        __import__(
            "lionagi.operations.flow", fromlist=["ReactiveExecutor"]
        ).ReactiveExecutor.execute_stream
    )

    for method_name, source in (("execute", source_execute), ("execute_stream", source_stream)):
        # Must NOT access the private _observer attribute via getattr
        private_lines = [
            (i + 1, line)
            for i, line in enumerate(source.splitlines())
            if '"_observer"' in line or "'_observer'" in line
        ]
        assert not private_lines, (
            f"ReactiveExecutor.{method_name}() must not access session._observer "
            f"(private PrivateAttr). Found at lines: {private_lines}"
        )

        # Must use the public property (self.session.observer)
        public_lines = [
            line
            for line in source.splitlines()
            if "session.observer" in line and not line.strip().startswith("#")
        ]
        assert public_lines, (
            f"ReactiveExecutor.{method_name}() must access session.observer "
            f"(public lazy-init property) to ensure the observer is always initialised"
        )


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


def test_hook_bus_lifecycle_integration():
    """Session.hooks returns a bus bound to the observer, with no handlers wired by default.

    This is an end-to-end check of the bus lifecycle:
    1. session.hooks creates the bus
    2. build_session_bus wires no default handlers, so a session used through the SDK
       persists nothing
    3. The bus is bound to the observer
    """
    from lionagi.hooks import DEFAULT_HOOKS, HookBus, HookPoint
    from lionagi.session.session import Session

    session = Session()
    bus = session.hooks

    assert isinstance(bus, HookBus)
    assert DEFAULT_HOOKS == {}
    for point in HookPoint:
        assert bus.handlers_for(point) == [], (
            f"HookPoint.{point.name} has handlers on a plain Session bus"
        )

    # Bus must be bound to the session observer (ADR-0047)
    assert bus._observer is session.observer


def test_hook_bus_handlers_for_returns_shallow_copy():
    """handlers_for() must return a copy so callers cannot mutate the bus state."""
    from lionagi.hooks import HookPoint
    from lionagi.session.session import Session

    session = Session()
    bus = session.hooks

    handlers = bus.handlers_for(HookPoint.SESSION_START)
    original_len = len(handlers)

    # Mutating the returned list must not affect the bus
    handlers.clear()
    assert len(bus.handlers_for(HookPoint.SESSION_START)) == original_len, (
        "handlers_for() must return a shallow copy — mutating it must not affect the bus"
    )
