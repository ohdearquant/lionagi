# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests that cancelled operations and API calls use EventStatus.CANCELLED."""

import asyncio

import pytest

from lionagi import Operation, Session
from lionagi.protocols.generic.event import EventStatus


@pytest.mark.slow
@pytest.mark.asyncio
async def test_cancelled_vs_failed_status():
    """Test that cancelled operations are distinct from failed operations."""
    session = Session()
    started_cancelled = asyncio.Event()

    @session.operation()
    async def failing():
        raise ValueError("This is a failure")

    @session.operation()
    async def slow():
        started_cancelled.set()
        await asyncio.sleep(100)
        return "should_not_reach_here"

    # Test failed operation
    op_failed = Operation(operation="failing")
    await session.flow([op_failed])  # a business failure is captured, not raised

    # Failed operation should have FAILED status
    assert op_failed.execution.status == EventStatus.FAILED
    assert isinstance(op_failed.execution.error, ValueError)
    assert "This is a failure" in str(op_failed.execution.error)

    # Test cancelled operation - use an event to avoid fixed sleeps
    op_cancelled = Operation(operation="slow")
    task = asyncio.create_task(session.flow([op_cancelled]))
    await asyncio.wait_for(started_cancelled.wait(), timeout=2.0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    # Cancelled operation should have CANCELLED status
    assert op_cancelled.execution.status == EventStatus.CANCELLED

    # Verify they are different
    assert op_failed.execution.status != op_cancelled.execution.status


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
