# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import BaseModel

from lionagi import Branch, Session
from lionagi.operations.node import BranchOperations, Operation
from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.graph.node import Node


# Test fixtures and utilities
class OpParams(BaseModel):
    """Test BaseModel for parameters."""

    instruction: str
    count: int = 1
    enabled: bool = True


def _mock(monkeypatch: pytest.MonkeyPatch, name: str, method) -> None:
    """Puts `method` in the place of a method of every Branch."""
    monkeypatch.setattr(Branch, name, method, raising=False)


def test_branch_operations_vocabulary_resolves_on_fresh_branch():
    """Every advertised operation must be dispatchable by a plain Branch."""
    operations = set(get_args(BranchOperations))
    branch = Branch()

    assert {"run", "chat_and_record"} <= operations
    assert "select" not in operations
    assert [name for name in operations if branch.get_operation(name) is None] == []


# Test Operation creation and properties
def test_operation_creation():
    """Test creating an Operation with various parameter types."""
    # Test with dict parameters
    op1 = Operation(
        operation="chat",
        parameters={"instruction": "Hello", "temperature": 0.7},
    )
    assert op1.operation == "chat"
    assert op1.parameters["instruction"] == "Hello"
    assert op1.parameters["temperature"] == 0.7

    # Test with BaseModel parameters
    params = OpParams(instruction="Test instruction", count=5)
    op2 = Operation(operation="operate", parameters=params)
    assert op2.operation == "operate"
    assert isinstance(op2.parameters, OpParams)
    assert op2.parameters.instruction == "Test instruction"

    # Test with default parameters
    op3 = Operation(operation="parse")
    assert op3.operation == "parse"
    assert op3.parameters == {}


def test_operation_branch_id():
    """Test setting branch_id."""
    op = Operation(operation="chat")

    # Test setting with valid UUID string
    test_uuid_str = "12345678-1234-4678-9234-567812345678"
    op.branch_id = test_uuid_str
    assert op.branch_id == UUID(test_uuid_str)
    assert "branch_id" not in op.metadata

    # Test setting with UUID object
    test_uuid = UUID("87654321-4321-4765-8321-876543218765")
    op.branch_id = test_uuid
    assert str(op.branch_id) == str(test_uuid)

    # Test setting to None
    op.branch_id = None
    assert op.branch_id is None
    assert "branch_id" not in op.metadata


def test_operation_response_property():
    """Test response property."""
    op = Operation(operation="chat")

    # Initially no response
    assert op.response is None

    # Set response through execution
    op.execution.response = "test_response"
    assert op.response == "test_response"


# Test async operations
@pytest.mark.asyncio
async def test_operation_invoke_chat(monkeypatch: pytest.MonkeyPatch):
    """Test running a chat operation."""
    op = Operation(operation="chat", parameters={"instruction": "Hello, how are you?"})

    async def mock_chat(**kwargs):
        return f"chat_response: {kwargs.get('instruction', 'default')}"

    chat = AsyncMock(side_effect=mock_chat)
    _mock(monkeypatch, "chat", chat)
    session = Session()

    clock = iter((100.0, 100.25, 100.25))
    monkeypatch.setattr(
        "lionagi.conversation._flow.time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    await session.flow([op])

    # Verify operation was called
    chat.assert_called_once_with(instruction="Hello, how are you?")

    # Verify execution status
    assert op.execution.status == EventStatus.COMPLETED
    assert op.response == "chat_response: Hello, how are you?"
    assert op.branch_id == session.default_branch.id
    assert op.execution.duration == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_operation_invoke_with_basemodel_params(monkeypatch: pytest.MonkeyPatch):
    """Test running an operation with BaseModel parameters."""
    params = OpParams(instruction="Complex task", count=3, enabled=False)
    op = Operation(operation="operate", parameters=params)

    operate = AsyncMock(return_value={"operation": "operate", "result": "success"})
    _mock(monkeypatch, "operate", operate)

    await Session().flow([op])

    # Verify the method was called with unpacked parameters
    operate.assert_called_once_with(instruction="Complex task", count=3, enabled=False)

    # Verify response
    assert op.response == {"operation": "operate", "result": "success"}


@pytest.mark.asyncio
async def test_operation_invoke_streaming(monkeypatch: pytest.MonkeyPatch):
    """Test running a streaming operation (ReActStream)."""
    op = Operation(operation="ReActStream", parameters={"query": "stream test"})

    async def mock_stream(**kwargs):
        """Mock streaming operation."""
        for i in range(3):
            yield f"stream_chunk_{i}"

    _mock(monkeypatch, "ReActStream", staticmethod(mock_stream))

    await Session().flow([op])

    # Verify response is a list of streamed chunks
    assert op.response == [
        "stream_chunk_0",
        "stream_chunk_1",
        "stream_chunk_2",
    ]
    assert op.execution.status == EventStatus.COMPLETED


@pytest.mark.asyncio
async def test_operation_invoke_all_operations(monkeypatch: pytest.MonkeyPatch):
    """Test running all supported operation types, and functions the Session knows."""
    operations_and_expected = [
        ("chat", "chat_response: test"),
        ("operate", {"operation": "operate", "result": "success"}),
        ("communicate", "communicate_response"),
        ("parse", {"parsed": True}),
        ("ReAct", {"react": "result"}),
        ("select", "selected_option"),
        ("translate", "translated_text"),
        ("interpret", {"interpretation": "complete"}),
        ("act", {"action": "taken"}),
    ]
    session = Session()
    for name, answer in operations_and_expected:
        method = AsyncMock(return_value=answer)
        if name in ("select", "translate"):
            session.register_operation(name, method)
        else:
            _mock(monkeypatch, name, method)

    for op_type, expected_response in operations_and_expected:
        op = Operation(operation=op_type, parameters={"instruction": "test"})
        await session.flow([op])
        assert op.response == expected_response
        assert op.execution.status == EventStatus.COMPLETED


@pytest.mark.asyncio
async def test_operation_invoke_invalid_operation():
    """Test running an operation with invalid operation type."""
    # Create operation with valid type first
    op = Operation(operation="chat")
    # Then change to invalid type (bypassing validation)
    op.operation = "invalid_operation"

    # the unsupported-operation error is captured as FAILED state
    await Session().flow([op])
    assert op.execution.status == EventStatus.FAILED
    assert "Unsupported operation type" in str(op.execution.error)


def test_operation_inheritance():
    """An Operation is an Element, and no Node, that keeps the state of its execution."""
    op = Operation(operation="chat")

    # Test Element properties
    assert isinstance(op, Element) and not isinstance(op, Node)
    assert hasattr(op, "id")
    assert hasattr(op, "metadata")
    # op.id is an UUID object
    assert isinstance(op.id, UUID)

    # its execution
    assert hasattr(op, "execution")
    assert op.execution.status == EventStatus.PENDING


def test_operation_serialization():
    """Test serialization of Operation with different parameter types."""
    # Test with dict parameters
    op1 = Operation(
        operation="chat",
        parameters={"instruction": "Hello", "temperature": 0.7},
    )
    data1 = op1.model_dump()
    assert data1["operation"] == "chat"

    # Test with BaseModel parameters
    params = OpParams(instruction="Test", count=5)
    op2 = Operation(operation="operate", parameters=params)
    # The Operation keeps the BaseModel instance as is
    assert isinstance(op2.parameters, OpParams)
    data2 = op2.model_dump()
    assert data2["operation"] == "operate"


@pytest.mark.asyncio
async def test_operation_concurrent_invocations(monkeypatch: pytest.MonkeyPatch):
    """Test multiple operations can run concurrently."""

    async def mock_chat(**kwargs):
        await asyncio.sleep(0.01)  # Small delay
        return f"chat_response: {kwargs.get('instruction', 'default')}"

    _mock(monkeypatch, "chat", AsyncMock(side_effect=mock_chat))

    # Create multiple operations
    ops = [Operation(operation="chat", parameters={"instruction": f"Task {i}"}) for i in range(5)]

    # Run all operations concurrently
    await Session().flow(ops)

    # Verify all completed successfully
    for i, op in enumerate(ops):
        assert op.execution.status == EventStatus.COMPLETED
        assert op.response == f"chat_response: Task {i}"


@pytest.mark.asyncio
async def test_operation_metadata_persistence(monkeypatch: pytest.MonkeyPatch):
    """Test that metadata is the program's own through the life of the operation."""
    op = Operation(
        operation="chat",
        parameters={"instruction": "Test"},
        metadata={"custom_key": "custom_value", "priority": "high"},
    )

    # Check initial metadata
    assert op.metadata["custom_key"] == "custom_value"
    assert op.metadata["priority"] == "high"

    _mock(monkeypatch, "chat", AsyncMock(return_value="response"))
    await Session().flow([op])

    # The metadata is as it was: the flow writes none
    assert op.branch_id is not None
    assert op.metadata == {"custom_key": "custom_value", "priority": "high"}
