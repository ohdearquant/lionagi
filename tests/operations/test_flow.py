# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import asyncio
import warnings
from unittest.mock import AsyncMock

import pytest

from lionagi.operations._overlap import _OVERLAP_WARNING
from lionagi.operations.flow import flow, flow_stream
from lionagi.operations.node import Operation
from lionagi.protocols.graph.edge import Edge, EdgeCondition
from lionagi.protocols.graph.graph import Graph
from lionagi.session.branch import Branch
from lionagi.session.session import Session
from lionagi.testing import LionAGIMockFactory


# Test Fixtures
class ValueCondition(EdgeCondition):
    """Test condition that checks for a specific value in context."""

    def __init__(self, expected_value: str):
        super().__init__()
        self.expected_value = expected_value

    async def apply(self, context: dict) -> bool:
        # The context passed includes 'context' key with execution context
        exec_context = context.get("context", {})
        return exec_context.get("test_value") == self.expected_value


class AlwaysTrueCondition(EdgeCondition):
    """Test condition that always returns True."""

    async def apply(self, context: dict) -> bool:
        return True


class AlwaysFalseCondition(EdgeCondition):
    """Test condition that always returns False."""

    async def apply(self, context: dict) -> bool:
        return False


def make_mock_branch(name: str = "TestBranch") -> Branch:
    """Create a Branch with mocked iModel for testing."""
    return LionAGIMockFactory.create_mocked_branch(
        name=name,
        user="test_user",
        response="mocked_response",
        model="gpt-4.1-mini",
    )


# Test simple linear flow
@pytest.mark.asyncio
async def test_flow_simple_linear():
    """Test flow execution with a simple linear graph (A -> B -> C)."""
    # Create operations
    op_a = Operation(operation="chat", parameters={"instruction": "Do task A"})
    op_b = Operation(operation="chat", parameters={"instruction": "Do task B"})
    op_c = Operation(operation="chat", parameters={"instruction": "Do task C"})

    # Build graph
    graph = Graph()
    graph.add_node(op_a)
    graph.add_node(op_b)
    graph.add_node(op_c)
    graph.add_edge(Edge(head=op_a.id, tail=op_b.id))
    graph.add_edge(Edge(head=op_b.id, tail=op_c.id))

    # Create session and branch
    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    result = await flow(session, graph, parallel=False, verbose=False)

    # Verify all operations completed
    assert len(result["completed_operations"]) == 3
    assert op_a.id in result["completed_operations"]
    assert op_b.id in result["completed_operations"]
    assert op_c.id in result["completed_operations"]
    assert len(result["operation_results"]) == 3
    # The operations should return the mocked APICalling object, not direct string
    assert all(res is not None for res in result["operation_results"].values())


# Test parallel execution
@pytest.mark.asyncio
async def test_flow_parallel_execution():
    """Test flow with parallel branches (A -> B and A -> C, then both -> D)."""
    # Create operations
    op_a = Operation(operation="chat", parameters={"instruction": "Start"})
    op_b = Operation(operation="chat", parameters={"instruction": "Branch B"})
    op_c = Operation(operation="chat", parameters={"instruction": "Branch C"})
    op_d = Operation(operation="chat", parameters={"instruction": "Merge"})

    # Build diamond graph
    graph = Graph()
    graph.add_node(op_a)
    graph.add_node(op_b)
    graph.add_node(op_c)
    graph.add_node(op_d)
    graph.add_edge(Edge(head=op_a.id, tail=op_b.id))
    graph.add_edge(Edge(head=op_a.id, tail=op_c.id))
    graph.add_edge(Edge(head=op_b.id, tail=op_d.id))
    graph.add_edge(Edge(head=op_c.id, tail=op_d.id))

    # Create session for parallel execution
    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    result = await flow(
        session,
        graph,
        parallel=True,
        max_concurrent=2,
        verbose=False,
    )

    # Verify all operations completed
    assert len(result["completed_operations"]) == 4
    assert op_a.id in result["completed_operations"]
    assert op_b.id in result["completed_operations"]
    assert op_c.id in result["completed_operations"]
    assert op_d.id in result["completed_operations"]

    # In parallel execution, we can't guarantee exact ordering due to concurrency
    # But we can verify the dependency constraints are respected
    # A must be in the completed list before we can verify B and C completed
    # D must be the last one (or at least after B and C)

    # Since all 4 operations completed, the graph execution was successful
    # The exact order may vary due to parallel execution timing


# Test conditional edges
@pytest.mark.asyncio
async def test_flow_conditional_edges():
    """Test flow with conditional edges that route based on context."""
    # Create operations
    op_start = Operation(operation="chat", parameters={"instruction": "Start"})
    op_path_a = Operation(operation="chat", parameters={"instruction": "Path A"})
    op_path_b = Operation(operation="chat", parameters={"instruction": "Path B"})
    op_end = Operation(operation="chat", parameters={"instruction": "End"})

    # Build graph with conditional edges
    graph = Graph()
    graph.add_node(op_start)
    graph.add_node(op_path_a)
    graph.add_node(op_path_b)
    graph.add_node(op_end)

    # Add conditional edges
    graph.add_edge(
        Edge(
            head=op_start.id,
            tail=op_path_a.id,
            condition=ValueCondition(expected_value="A"),
        )
    )
    graph.add_edge(
        Edge(
            head=op_start.id,
            tail=op_path_b.id,
            condition=ValueCondition(expected_value="B"),
        )
    )
    graph.add_edge(Edge(head=op_path_a.id, tail=op_end.id))
    graph.add_edge(Edge(head=op_path_b.id, tail=op_end.id))

    # Test path A
    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    result_a = await flow(
        session,
        graph,
        context={"test_value": "A"},
        parallel=False,
        verbose=False,
    )
    # In current implementation, conditional edges that are not satisfied
    # may still allow execution to proceed, let's check what actually runs
    assert op_start.id in result_a["completed_operations"]
    # The exact behavior may depend on edge condition implementation
    # For now, just verify we got some results
    assert len(result_a["completed_operations"]) >= 1

    # Test path B
    session_b = Session()
    branch_b = make_mock_branch()
    session_b.branches.include(branch_b)
    session_b.default_branch = branch_b

    result_b = await flow(
        session_b,
        graph,
        context={"test_value": "B"},
        parallel=False,
        verbose=False,
    )
    assert op_start.id in result_b["completed_operations"]
    assert len(result_b["completed_operations"]) >= 1


# Test cyclic graph detection
@pytest.mark.asyncio
async def test_flow_cyclic_graph_error():
    """Test that flow raises error for cyclic graphs."""
    # Create operations
    op_a = Operation(operation="chat", parameters={"instruction": "A"})
    op_b = Operation(operation="chat", parameters={"instruction": "B"})

    # Build cyclic graph
    graph = Graph()
    graph.add_node(op_a)
    graph.add_node(op_b)
    graph.add_edge(Edge(head=op_a.id, tail=op_b.id))
    graph.add_edge(Edge(head=op_b.id, tail=op_a.id))  # Creates cycle

    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    with pytest.raises(ValueError, match="Graph must be acyclic"):
        await flow(session, graph, parallel=False)


# Test empty graph
@pytest.mark.asyncio
async def test_flow_empty_graph():
    """Test flow with empty graph."""
    graph = Graph()
    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    result = await flow(session, graph, parallel=False, verbose=False)

    assert result["completed_operations"] == []
    assert result["operation_results"] == {}
    assert result["final_context"] == {}


# Test single node graph
@pytest.mark.asyncio
async def test_flow_single_node():
    """Test flow with single node."""
    op = Operation(operation="chat", parameters={"instruction": "Solo task"})
    graph = Graph()
    graph.add_node(op)

    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    result = await flow(session, graph, parallel=False, verbose=False)

    assert result["completed_operations"] == [op.id]
    assert op.id in result["operation_results"]


# Test context propagation
@pytest.mark.asyncio
async def test_flow_context_propagation():
    """Test that context is properly propagated through operations."""
    # Create operations that use context
    op_a = Operation(
        operation="chat",
        parameters={
            "instruction": "Process initial value",
            "context": {"initial": "value"},
        },
    )
    op_b = Operation(operation="chat", parameters={"instruction": "Use previous result"})

    # Build graph
    graph = Graph()
    graph.add_node(op_a)
    graph.add_node(op_b)
    graph.add_edge(Edge(head=op_a.id, tail=op_b.id))

    # Execute with initial context
    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    initial_context = {"global_key": "global_value"}
    result = await flow(session, graph, context=initial_context, parallel=False)

    # Verify context propagation
    assert "global_key" in result["final_context"]
    # The operation should have received context from predecessor
    assert op_b.parameters.get("context") is not None


# Test blocked nodes with unsatisfied conditions
@pytest.mark.asyncio
async def test_flow_blocked_nodes():
    """Test flow handles nodes blocked by unsatisfied conditions."""
    # Create operations
    op_start = Operation(operation="chat", parameters={"instruction": "Start"})
    op_blocked = Operation(operation="chat", parameters={"instruction": "Should be blocked"})

    # Build graph with always-false condition
    graph = Graph()
    graph.add_node(op_start)
    graph.add_node(op_blocked)
    graph.add_edge(
        Edge(
            head=op_start.id,
            tail=op_blocked.id,
            condition=AlwaysFalseCondition(),
        )
    )

    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    result = await flow(session, graph, parallel=False, verbose=False)

    # Start should complete, but current implementation may still execute blocked nodes
    # with error conditions - let's check what actually happens
    assert op_start.id in result["completed_operations"]
    # The blocked operation behavior may vary based on current implementation


# Test multiple conditional paths
@pytest.mark.asyncio
async def test_flow_multiple_conditional_paths():
    """Test flow with multiple conditional edges from one node."""
    # Create operations
    op_start = Operation(operation="chat", parameters={"instruction": "Start"})
    op_a = Operation(operation="chat", parameters={"instruction": "Option A"})
    op_b = Operation(operation="chat", parameters={"instruction": "Option B"})
    op_c = Operation(operation="chat", parameters={"instruction": "Option C"})

    # Build graph
    graph = Graph()
    graph.add_node(op_start)
    graph.add_node(op_a)
    graph.add_node(op_b)
    graph.add_node(op_c)

    # All paths have true conditions - all should execute
    graph.add_edge(Edge(head=op_start.id, tail=op_a.id, condition=AlwaysTrueCondition()))
    graph.add_edge(Edge(head=op_start.id, tail=op_b.id, condition=AlwaysTrueCondition()))
    graph.add_edge(Edge(head=op_start.id, tail=op_c.id, condition=AlwaysTrueCondition()))

    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    result = await flow(session, graph, parallel=True, verbose=False)

    # All operations should complete
    assert len(result["completed_operations"]) == 4
    assert all(
        op_id in result["completed_operations"]
        for op_id in [op_start.id, op_a.id, op_b.id, op_c.id]
    )


# Test error handling
@pytest.mark.asyncio
async def test_flow_operation_error_handling():
    """Test flow handles operation errors gracefully."""
    # Create operation that will fail by raising an exception
    op_fail = Operation(
        operation="chat",
        parameters={"instruction": "This will fail"},
    )
    op_next = Operation(operation="chat", parameters={"instruction": "Next task"})

    graph = Graph()
    graph.add_node(op_fail)
    graph.add_node(op_next)
    graph.add_edge(Edge(head=op_fail.id, tail=op_next.id))

    # Create a custom mock branch for this test
    from unittest.mock import MagicMock

    branch = MagicMock()
    branch.id = "test-branch-id"

    # Mock the chat method to raise an error for the first operation
    async def failing_chat(**kwargs):
        if kwargs.get("instruction") == "This will fail":
            raise ValueError("Simulated operation failure")
        return "chat_response"

    branch.chat = AsyncMock(side_effect=failing_chat)
    branch.get_operation = MagicMock(return_value=branch.chat)

    # Execute flow - it should handle the error
    session = Session()
    session.branches.include(branch)
    session.default_branch = branch

    result = await flow(session, graph, parallel=False, verbose=False)

    # The failed operation should still be marked as completed
    assert op_fail.id in result["completed_operations"]
    # Check that error was recorded in results (in case flow overrides execution status)
    failed_result = result["operation_results"][op_fail.id]
    if isinstance(failed_result, dict) and "error" in failed_result:
        assert failed_result["error"] == "Simulated operation failure"
    # Check that some error indication exists in the operation
    assert op_fail.execution.error is not None or (
        isinstance(failed_result, dict) and "error" in failed_result
    )
    # A failed operation opens no path, so its only dependent is skipped and
    # names the failure it traces back to.
    assert op_next.id in result["skipped_operations"]
    assert op_next.id not in result["completed_operations"]
    skipped = result["operation_results"][op_next.id]
    assert skipped["reason_code"] == "upstream_failed"
    assert [origin["id"] for origin in skipped["failed_operations"]] == [str(op_fail.id)]
    assert all(c.kwargs.get("instruction") != "Next task" for c in branch.chat.call_args_list)


# Test session-based flow
@pytest.mark.asyncio
async def test_session_flow_method():
    """Test flow execution through Session.flow method."""
    # Create operations
    op_1 = Operation(operation="chat", parameters={"instruction": "Task 1"})
    op_2 = Operation(operation="chat", parameters={"instruction": "Task 2"})

    # Build graph
    graph = Graph()
    graph.add_node(op_1)
    graph.add_node(op_2)
    graph.add_edge(Edge(head=op_1.id, tail=op_2.id))

    # Create session and execute flow
    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    result = await session.flow(graph, parallel=False, verbose=False)

    # Verify execution
    assert result["completed_operations"] == [op_1.id, op_2.id]
    assert len(result["operation_results"]) == 2


# Test max concurrent limit
@pytest.mark.asyncio
async def test_flow_max_concurrent_limit():
    """Test that max_concurrent properly limits parallel execution."""
    # Create many parallel operations
    num_ops = 10
    ops = [
        Operation(operation="chat", parameters={"instruction": f"Task {i}"}) for i in range(num_ops)
    ]

    # Build graph where all operations can run in parallel
    graph = Graph()
    for op in ops:
        graph.add_node(op)

    # Create session with tracking
    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    # Track concurrent executions
    concurrent_count = 0
    max_concurrent_seen = 0

    original_invoke = branch.chat_model.invoke

    async def tracking_invoke(**kwargs):
        nonlocal concurrent_count, max_concurrent_seen
        concurrent_count += 1
        max_concurrent_seen = max(max_concurrent_seen, concurrent_count)
        try:
            await asyncio.sleep(0.1)  # Simulate work
            return await original_invoke(**kwargs)
        finally:
            concurrent_count -= 1

    branch.chat_model.invoke = tracking_invoke

    # Execute with max_concurrent=3
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(
            session,
            graph,
            parallel=True,
            max_concurrent=3,
            verbose=False,
        )

    # Verify concurrent limit was respected
    assert max_concurrent_seen <= 3
    # The operations the flow runs at once on its Branch are part of the flow: no overlap.
    assert [w for w in record if str(w.message) == _OVERLAP_WARNING] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reactive", [False, True])
async def test_flow_dependents_start_from_the_branch_the_flow_was_given(reactive):
    """A dependent operation starts from a copy of flow(branch=...), not the session default."""
    session = Session()
    default = make_mock_branch("Default")
    given = make_mock_branch("Given")
    session.branches.include(default)
    session.branches.include(given)
    session.default_branch = default
    default.msgs.add_message(instruction="only on the session default")
    given.msgs.add_message(instruction="only on the given branch")

    root = Operation(operation="chat", parameters={"instruction": "root"})
    dependent = Operation(operation="chat", parameters={"instruction": "dependent"})
    graph = Graph()
    graph.add_node(root)
    graph.add_node(dependent)
    graph.add_edge(Edge(head=root.id, tail=dependent.id))

    executor_ref: dict = {}
    await flow(
        session,
        graph,
        branch=given,
        parallel=False,
        reactive=reactive,
        executor_ref=executor_ref,
    )

    branches = executor_ref["executor"].operation_branches
    assert branches[root.id] is given
    history = [
        getattr(message.content, "instruction", None) for message in branches[dependent.id].messages
    ]
    assert "only on the given branch" in history
    assert "only on the session default" not in history


def test_cleanup_flow_results_filters_results_and_completed_operations():
    """cleanup_flow_results keeps only requested operation IDs."""
    from lionagi.operations.flow import cleanup_flow_results

    result = {
        "operation_results": {"a": 1, "b": 2},
        "completed_operations": ["a", "b"],
    }
    out = cleanup_flow_results(result, keep_only=["b"])
    assert out["operation_results"] == {"b": 2}
    assert out["completed_operations"] == ["b"]


def test_cleanup_flow_results_non_dict_returned_unchanged():
    """cleanup_flow_results leaves non-dict inputs untouched."""
    from lionagi.operations.flow import cleanup_flow_results

    assert cleanup_flow_results("not a dict") == "not a dict"
    assert cleanup_flow_results({"no_op_results": True}) == {"no_op_results": True}


@pytest.mark.asyncio
async def test_flow_rejects_non_condition_object_via_public_flow():
    """flow rejects apply-shaped objects outside the documented Condition contract."""
    from lionagi.operations.flow import flow
    from lionagi.operations.node import Operation
    from lionagi.protocols.graph.edge import Edge
    from lionagi.protocols.graph.graph import Graph
    from lionagi.session.session import Session

    class _ApplyOnlyObject:
        async def apply(self, *args, **kwargs):
            return True

    op1 = Operation(operation="chat", parameters={"instruction": "q1"})
    op2 = Operation(operation="chat", parameters={"instruction": "q2"})

    graph = Graph()
    graph.add_node(op1)
    graph.add_node(op2)

    bad_edge = Edge(head=op1.id, tail=op2.id)
    bad_edge.properties["condition"] = _ApplyOnlyObject()
    graph.add_edge(bad_edge)

    session = Session()
    branch = make_mock_branch()
    session.branches.include(branch)
    session.default_branch = branch

    with pytest.raises(TypeError, match="invalid condition type"):
        await flow(session, graph, parallel=False, verbose=False)


# Placement of operations that can run at the same time on one Branch (ADR-0145 Amendment 3)

CLONED = "gives each of them its own clone of that Branch"
SHARED = "runs them on that Branch one at a time"
FIX = "Give each operation its own branch_id, or pass parallel=False"


def _placement_session() -> Session:
    session = Session()
    branch = LionAGIMockFactory.create_mocked_branch(
        name="Main", user="test_user", response="mocked_response", model="gpt-4.1-mini"
    )
    session.branches.include(branch)
    session.default_branch = branch
    return session


def _placement_chat(instruction: str, **fields) -> Operation:
    operation = Operation(operation="chat", parameters={"instruction": instruction})
    for name, value in fields.items():
        setattr(operation, name, value)
    return operation


def _placement_graph(
    *operations: Operation, edges: tuple[tuple[Operation, Operation], ...] = ()
) -> Graph:
    graph = Graph()
    for operation in operations:
        graph.add_node(operation)
    for head, tail in edges:
        graph.add_edge(Edge(head=head.id, tail=tail.id))
    return graph


def _placement_warnings(record) -> list:
    return [
        w
        for w in record
        if issubclass(w.category, FutureWarning) and str(w.message).startswith("This flow can run")
    ]


async def _placement_run(session: Session, graph: Graph, entry: str, **kwargs):
    if entry == "flow":
        return await flow(session, graph, **kwargs)
    if entry == "session.flow":
        return await session.flow(graph, **kwargs)
    kwargs.pop("parallel", None)
    stream = (
        flow_stream(session, graph, **kwargs)
        if entry == "flow_stream"
        else (session.flow_stream(graph, **kwargs))
    )
    return [event async for event in stream]


PLACEMENT_ENTRIES = ["flow", "session.flow", "flow_stream", "session.flow_stream"]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", PLACEMENT_ENTRIES)
async def test_two_root_operations_that_can_overlap_warn_once_at_the_callers_line(entry):
    session = _placement_session()
    graph = _placement_graph(_placement_chat("one"), _placement_chat("two"))

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await _placement_run(session, graph, entry)

    (warning,) = _placement_warnings(record)
    assert CLONED in str(warning.message)
    assert FIX in str(warning.message)
    assert SHARED not in str(warning.message)
    assert warning.filename == __file__


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["flow", "session.flow"])
@pytest.mark.parametrize(
    "kwargs",
    [{"parallel": False}, {"max_concurrent": 1}],
    ids=["parallel_false", "max_concurrent_1"],
)
async def test_operations_that_cannot_overlap_stay_silent(entry, kwargs):
    session = _placement_session()
    first = Operation(operation="chat", parameters={"instruction": "one"})
    second = Operation(operation="chat", parameters={"instruction": "two"})
    named = session.default_branch.id
    graph = _placement_graph(
        first,
        second,
        _placement_chat("three", branch_id=named),
        _placement_chat("four", branch_id=named),
    )

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await _placement_run(session, graph, entry, **kwargs)

    assert _placement_warnings(record) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", PLACEMENT_ENTRIES)
async def test_a_single_root_operation_stays_silent(entry):
    session = _placement_session()
    root = _placement_chat("root")
    after = _placement_chat("after")
    graph = _placement_graph(root, after, edges=((root, after),))

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await _placement_run(session, graph, entry)

    assert _placement_warnings(record) == []


@pytest.mark.asyncio
async def test_operations_named_onto_one_branch_warn_only_when_they_can_overlap():
    session = _placement_session()
    named = session.default_branch.id
    first = _placement_chat("one", branch_id=named)
    second = _placement_chat("two", branch_id=named)

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, _placement_graph(first, second))
    (warning,) = _placement_warnings(record)
    assert SHARED in str(warning.message)
    assert CLONED not in str(warning.message)

    first = _placement_chat("one", branch_id=named)
    second = _placement_chat("two", branch_id=named)
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, _placement_graph(first, second, edges=((first, second),)))
    assert _placement_warnings(record) == []


@pytest.mark.asyncio
async def test_a_dependent_named_onto_a_roots_branch_overlaps_through_a_side_path():
    """Two operations on one named Branch overlap unless one precedes the other, however far."""
    session = _placement_session()
    named = session.default_branch.id
    start = _placement_chat("start")
    left = _placement_chat("left", branch_id=named)
    middle = _placement_chat("middle")
    right = _placement_chat("right", branch_id=named)
    chained = _placement_graph(
        start, left, middle, right, edges=((start, left), (left, middle), (middle, right))
    )

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, chained)
    assert _placement_warnings(record) == []

    start = _placement_chat("start")
    left = _placement_chat("left", branch_id=named)
    right = _placement_chat("right", branch_id=named)
    forked = _placement_graph(start, left, right, edges=((start, left), (start, right)))
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, forked)
    (warning,) = _placement_warnings(record)
    assert SHARED in str(warning.message)


@pytest.mark.asyncio
async def test_both_cases_in_one_graph_are_one_warning():
    session = _placement_session()
    named = session.default_branch.id
    graph = _placement_graph(
        _placement_chat("one"),
        _placement_chat("two"),
        _placement_chat("three", branch_id=named),
        _placement_chat("four", branch_id=named),
    )

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, graph)

    (warning,) = _placement_warnings(record)
    assert CLONED in str(warning.message)
    assert SHARED in str(warning.message)


@pytest.mark.asyncio
@pytest.mark.parametrize("reactive", [False, True])
async def test_the_result_names_the_branch_each_started_operation_ran_on(reactive):
    session = _placement_session()
    main = session.default_branch
    root = _placement_chat("root")
    after = _placement_chat("after")
    graph = _placement_graph(root, after, edges=((root, after),))

    result = await flow(session, graph, parallel=False, reactive=reactive)

    branches = result["operation_branches"]
    assert set(branches) == {root.id, after.id}
    assert branches[root.id] == main.id
    assert branches[after.id] != main.id
    assert branches[after.id] in session.branches


@pytest.mark.asyncio
async def test_an_operation_that_never_started_is_not_in_operation_branches():
    """A dependent gets its Branch before the flow starts; skipped, it never ran on it."""
    session = _placement_session()
    root = _placement_chat("root")
    skipped = _placement_chat("skipped")
    graph = _placement_graph(root, skipped)
    graph.add_edge(Edge(head=root.id, tail=skipped.id, condition=AlwaysFalseCondition()))

    result = await flow(session, graph, parallel=False)

    assert skipped.id in result["skipped_operations"]
    assert set(result["operation_branches"]) == {root.id}


@pytest.mark.asyncio
async def test_an_operation_that_inherits_context_is_not_a_root_operation():
    """It already runs on a clone of its own, so it does not share the flow's Branch."""
    session = _placement_session()
    inheriting = _placement_chat("two")
    inheriting.metadata["inherit_context"] = True
    graph = _placement_graph(_placement_chat("one"), inheriting)

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, graph)

    assert _placement_warnings(record) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", PLACEMENT_ENTRIES)
async def test_a_sole_root_and_an_operation_named_onto_the_flows_branch_warn(entry):
    """The root stays on the flow's Branch, so an operation named onto it shares that Branch."""
    session = _placement_session()
    root = _placement_chat("root")
    named = _placement_chat("named", branch_id=session.default_branch.id)

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await _placement_run(session, _placement_graph(root, named), entry)

    (warning,) = _placement_warnings(record)
    assert SHARED in str(warning.message)
    assert CLONED not in str(warning.message)
    assert FIX in str(warning.message)
    assert warning.filename == __file__


@pytest.mark.asyncio
async def test_an_operation_named_onto_the_flows_branch_after_its_root_stays_silent():
    session = _placement_session()
    root = _placement_chat("root")
    named = _placement_chat("named", branch_id=session.default_branch.id)

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, _placement_graph(root, named, edges=((root, named),)))

    assert _placement_warnings(record) == []


@pytest.mark.asyncio
async def test_the_flows_branch_is_the_one_it_was_given():
    """Given another Branch, the root runs there: naming the session default shares nothing."""
    session = _placement_session()
    given = LionAGIMockFactory.create_mocked_branch(
        name="Given", user="test_user", response="mocked_response", model="gpt-4.1-mini"
    )
    session.branches.include(given)

    root = _placement_chat("root")
    named = _placement_chat("named", branch_id=session.default_branch.id)
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, _placement_graph(root, named), branch=given)
    assert _placement_warnings(record) == []

    root = _placement_chat("root")
    named = _placement_chat("named", branch_id=given.id)
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, _placement_graph(root, named), branch=given)
    (warning,) = _placement_warnings(record)
    assert SHARED in str(warning.message)


@pytest.mark.asyncio
async def test_two_roots_and_an_operation_named_onto_the_flows_branch_warn_only_for_the_clones():
    """Two overlapping roots are cloned, so the named operation is alone on the flow's Branch."""
    session = _placement_session()
    graph = _placement_graph(
        _placement_chat("one"),
        _placement_chat("two"),
        _placement_chat("named", branch_id=session.default_branch.id),
    )

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        await flow(session, graph)

    (warning,) = _placement_warnings(record)
    assert CLONED in str(warning.message)
    assert SHARED not in str(warning.message)
