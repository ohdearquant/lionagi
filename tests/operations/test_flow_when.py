# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``when``, the condition of an operation in a flow: what it is given, when it is asked and what
becomes of the operation."""

import pytest

from lionagi import Branch, Operation, Session
from lionagi._errors import OperationError
from lionagi.protocols.generic.event import EventStatus


def create_mock_branch(name: str = "TestBranch") -> Branch:
    """A Branch whose model says what it was asked, and keeps it."""
    history = []

    def model(view):
        asked = view[-1].content.removeprefix("Instruction: ")
        history.append(("chat", asked))
        return f"Result for: {asked}"

    branch = Branch(user="test_user", name=name, chat_model=model)
    branch.metadata["execution_history"] = history
    return branch


def _step_session() -> Session:
    """A session whose ``step`` operation succeeds without a model."""

    async def step(**kwargs):
        return kwargs.get("instruction")

    session = Session(default_branch=Branch(user="test", name="test"))
    session.register_operation("step", step)
    return session


def _chat(instruction: str, *after: Operation, **fields) -> Operation:
    return Operation(
        operation="chat",
        parameters={"instruction": instruction},
        depends_on=tuple(before.id for before in after),
        **fields,
    )


def _step(instruction: str, *after: Operation, **fields) -> Operation:
    return Operation(
        operation="step",
        parameters={"instruction": instruction},
        depends_on=tuple(before.id for before in after),
        **fields,
    )


def _never(results, context):
    return False


@pytest.mark.asyncio
async def test_edge_condition_controls_traversal():
    """A false condition skips the operation rather than failing it."""
    start = _step("Start")
    path_true = _step(
        "True path", start, when=lambda results, context: context.get("test_value") is True
    )
    path_false = _step(
        "False path", start, when=lambda results, context: context.get("test_value") is False
    )

    result = await _step_session().flow(
        [start, path_true, path_false], context={"test_value": True}
    )

    assert result["failed_operations"] == []
    assert start.id in result["completed_operations"], "Start should complete"
    assert path_true.id in result["completed_operations"], "True path should complete"
    assert path_false.id not in result["completed_operations"], (
        "False path should NOT be in completed"
    )

    # Key regression check: false path should be skipped, not failed
    assert path_false.id in result.get("skipped_operations", []), "False path should be skipped"

    # Verify no error for skipped operation
    if path_false.id in result["operation_results"]:
        result_value = result["operation_results"][path_false.id]
        assert not isinstance(result_value, dict) or "error" not in result_value, (
            "Skipped operation should not have error result"
        )

    # Verify status is SKIPPED
    assert path_false.execution.status == EventStatus.SKIPPED, (
        "False path should have SKIPPED status"
    )


@pytest.mark.asyncio
async def test_custom_condition_protocol_executes_end_to_end():
    """A condition may be any callable, an async one too. It is asked once, with the results as
    the flow returns them, by id."""

    async def source(**kwargs):
        return "source-complete"

    async def target(**kwargs):
        return "target-complete"

    session = Session(default_branch=Branch(user="test", name="test"))
    session.register_operation("source", source)
    session.register_operation("target", target)

    class CountingCondition:
        def __init__(self) -> None:
            self.calls = 0

        async def __call__(self, results, context) -> bool:
            self.calls += 1
            return results[source_op.id] == "source-complete"

    condition = CountingCondition()
    branch = session.default_branch
    source_op = Operation(operation="source", branch_id=branch.id)
    target_op = Operation(
        operation="target", branch_id=branch.id, depends_on=(source_op.id,), when=condition
    )

    result = await session.flow([source_op, target_op], parallel=False)

    assert condition.calls == 1
    assert result["operation_results"][target_op.id] == "target-complete"


@pytest.mark.asyncio
async def test_spec_multiple_conditions_any_satisfied():
    """A condition reads the results of all it depends on, and one of its ways is enough."""
    source_a = _chat("Source A")
    source_b = _chat("Source B")
    target = _chat(
        "Target",
        source_a,
        source_b,
        when=lambda results, context: (
            results[source_a.id] == "Result for: Source A" or results[source_b.id] == "no"
        ),
    )
    session = Session(default_branch=create_mock_branch())

    result = await session.flow([source_a, source_b, target])

    assert target.id in result["completed_operations"], (
        "Target should execute when one of the ways of its condition is open"
    )
    assert source_a.id in result["completed_operations"]
    assert source_b.id in result["completed_operations"]


@pytest.mark.asyncio
async def test_none_condition_always_traverses():
    """An operation without a condition runs once what it depends on succeeded."""
    op1 = _step("Op1")
    op2 = _step("Op2", op1, when=None)

    result = await _step_session().flow([op1, op2])

    assert result["failed_operations"] == []
    assert op1.id in result["completed_operations"]
    assert op2.id in result["completed_operations"]
    assert op2.id not in result.get("skipped_operations", [])


@pytest.mark.asyncio
async def test_no_overlap_completed_skipped():
    """Operations cannot appear in both completed_operations and skipped_operations."""
    op1 = _chat("Op1")
    op2 = _chat("Op2", op1, when=_never)
    session = Session(default_branch=create_mock_branch())

    result = await session.flow([op1, op2])

    completed = set(result["completed_operations"])
    skipped = set(result.get("skipped_operations", []))

    overlap = completed & skipped
    assert not overlap, f"Operations {overlap} appear in both completed and skipped!"


@pytest.mark.asyncio
async def test_cascading_skip():
    """A skipped operation cascades: its dependents are also skipped (A->B->C, skip B, C skipped)."""
    op_a = _chat("A")
    op_b = _chat("B", op_a, when=_never)
    op_c = _chat("C", op_b)
    session = Session(default_branch=create_mock_branch())

    result = await session.flow([op_a, op_b, op_c])

    # A should complete
    assert op_a.id in result["completed_operations"]

    # B should be skipped due to false condition
    assert op_b.id not in result["completed_operations"]
    assert op_b.id in result.get("skipped_operations", [])

    # C should also be skipped (cascade)
    assert op_c.id not in result["completed_operations"]
    assert op_c.id in result.get("skipped_operations", [])


@pytest.mark.asyncio
async def test_performance_skip_expensive_operations():
    """Operations with a false condition are not invoked at all."""
    start = _chat("Start")
    expensive = _chat("Expensive", start, when=_never)
    branch = create_mock_branch("ExpensiveBranch")
    session = Session(default_branch=branch)

    result = await session.flow([start, expensive])

    assert branch.metadata["execution_history"] == [("chat", "Start")]
    assert expensive.id not in result["completed_operations"], (
        "Expensive operation should be skipped"
    )
    assert expensive.id not in result["failed_operations"]
    assert expensive.id not in result["operation_results"]


@pytest.mark.asyncio
async def test_spec_operation_state_reset_between_executions():
    """A second flow that is given an operation that ran counts it as completed, and does not ask
    the model again."""
    op = _chat("Stateless Op")
    session = Session(default_branch=create_mock_branch())

    result1 = await session.flow([op])
    assert op.id in result1["completed_operations"]

    branch2 = create_mock_branch("Branch2")
    session.include_branches(branch2)
    session.default_branch = branch2

    result2 = await session.flow([op])
    assert op.id in result2["completed_operations"], (
        "Operations should execute in second flow run without state carryover"
    )
    assert branch2.metadata["execution_history"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["flow", "flow_stream"])
async def test_a_condition_that_raises_fails_its_operation(way):
    """The operation has the status FAILED, its event and the stream say so, and what depends on it
    alone is skipped."""

    def broken(results, context):
        raise RuntimeError("no verdict")

    start = _step("Start")
    checked = _step("Checked", start, when=broken, name="checked")
    after = _step("After", checked)
    session = _step_session()

    if way == "flow":
        result = await session.flow([start, checked, after])
        assert result["failed_operations"] == [checked.id]
        assert result["skipped_operations"] == [after.id]
        assert result["operation_results"][after.id]["reason_code"] == "upstream_failed"
    else:
        heard = {
            e.operation_id: e.status async for e in session.flow_stream([start, checked, after])
        }
        assert heard[str(checked.id)] == "failed"
        assert heard[str(after.id)] == "skipped"

    assert checked.status == EventStatus.FAILED
    assert "no verdict" in str(checked.execution.error)
    told = [
        e.kind.rpartition(".")[2]
        for e in session.bus.events("flow.operation.")
        if e.payload["name"] == "checked"
    ]
    assert told == ["queued", "failed"]


@pytest.mark.asyncio
async def test_a_condition_is_asked_last_with_the_results_of_those_that_succeeded():
    """A gate that refused and failed operations close the way first."""
    asked: dict[str, dict] = {}

    def asks(name):
        def when(results, context):
            asked[name] = dict(results)
            return True

        return when

    async def refuse(**kwargs):
        return {"gate_verdict": "reject"}

    async def fail(**kwargs):
        raise RuntimeError("failed")

    session = _step_session()
    session.register_operation("refuse", refuse)
    session.register_operation("fail", fail)

    good = _step("good")
    bad = Operation(operation="fail")
    gate = Operation(operation="refuse", is_gate=True)
    behind_gate = _step("behind the gate", gate, when=asks("behind the gate"))
    behind_failure = _step("behind the failure", bad, when=asks("behind the failure"))
    join = _step("join", good, bad, when=asks("join"))

    result = await session.flow([good, bad, gate, behind_gate, behind_failure, join])

    assert asked == {"join": {good.id: "good"}}
    assert join.id in result["completed_operations"]
    assert behind_gate.response["reason_code"] == "upstream_gate_reject"
    assert behind_failure.response["reason_code"] == "upstream_failed"


@pytest.mark.asyncio
async def test_validation_invalid_edge_condition_type():
    """What cannot be called is refused as a condition when the operation is made."""
    with pytest.raises(ValueError, match="callable"):
        Operation(operation="chat", when="not_a_condition")


@pytest.mark.asyncio
async def test_validation_circular_conditional_dependency():
    """Operations that wait for each other are refused before a model is asked."""
    op_a = _chat("A", when=lambda results, context: True)
    op_b = _chat("B", op_a, when=lambda results, context: True)
    op_a.depends_on = (op_b.id,)
    branch = create_mock_branch()
    session = Session(default_branch=branch)

    with pytest.raises(OperationError, match="circle"):
        await session.flow([op_a, op_b])

    assert branch.metadata["execution_history"] == []


@pytest.mark.asyncio
async def test_behavior_diamond_pattern_with_conditions():
    """Diamond (START -> A|B -> END) routes correctly based on the conditions."""
    start = _chat("Start")
    path_a = _chat("Path A", start, when=lambda results, context: context.get("path") == "A")
    path_b = _chat("Path B", start, when=lambda results, context: context.get("path") == "B")
    end = _chat("End", path_a, path_b)
    graph = [start, path_a, path_b, end]

    session = Session()

    # Test with path A
    branch_a = create_mock_branch("BranchA")
    session.include_branches(branch_a)
    session.default_branch = branch_a

    result_a = await session.flow(graph, context={"path": "A"})

    assert start.id in result_a["completed_operations"]
    assert path_a.id in result_a["completed_operations"], "Path A should execute"
    assert path_b.id not in result_a["completed_operations"], "Path B should be skipped"
    assert end.id in result_a["completed_operations"], "End should execute after Path A"

    # Test with path B
    branch_b = create_mock_branch("BranchB")
    session.include_branches(branch_b)
    session.default_branch = branch_b

    # Set the operations back, so that the next flow runs them again
    for op in graph:
        op.execution.status = EventStatus.PENDING

    result_b = await session.flow(graph, context={"path": "B"})

    assert start.id in result_b["completed_operations"]
    assert path_a.id not in result_b["completed_operations"], "Path A should be skipped"
    assert path_b.id in result_b["completed_operations"], "Path B should execute"
    assert end.id in result_b["completed_operations"], "End should execute after Path B"


@pytest.mark.asyncio
async def test_behavior_multi_level_conditions():
    """Each condition passes only when the level of the context meets its threshold."""

    def at_least(level):
        return lambda results, context: context.get("level", 0) >= level

    start = _chat("Start")
    gate1 = _chat("Gate 1", start, when=at_least(1))
    gate2 = _chat("Gate 2", gate1, when=at_least(2))
    gate3 = _chat("Gate 3", gate2, when=at_least(3))
    graph = [start, gate1, gate2, gate3]

    session = Session()

    # Test with different levels
    test_cases = [
        (0, [start.id]),  # Only start
        (1, [start.id, gate1.id]),  # Start + Gate1
        (2, [start.id, gate1.id, gate2.id]),  # Start + Gate1 + Gate2
        (3, [start.id, gate1.id, gate2.id, gate3.id]),  # All gates
    ]

    for level, expected_ops in test_cases:
        # Reset operation states
        for op in graph:
            op.execution.status = EventStatus.PENDING

        branch = create_mock_branch(f"Level{level}")
        session.include_branches(branch)
        session.default_branch = branch

        result = await session.flow(graph, context={"level": level})

        for op_id in expected_ops:
            assert op_id in result["completed_operations"], (
                f"Level {level}: Operation {op_id} should execute"
            )

        # Check that operations beyond the level are not executed
        for op in graph:
            if op.id not in expected_ops:
                assert op.id not in result["completed_operations"], (
                    f"Level {level}: Operation {op.id} should NOT execute"
                )
