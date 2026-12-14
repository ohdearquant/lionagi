# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A fanout leg that fails is visible as a failure, everywhere it is read.

Fan-out is the partial-failure-across-N-parallel-legs pattern, so a failed leg
must be tellable apart from a quiet success at every surface that reads it: the
run's terminal status, the per-worker render, and the synthesis context. Before
this guard existed, the only signal feeding terminal status was an artifact
write error, and a failed leg rendered with the same placeholder as an empty
success — which a synthesis pass would then read as content.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from lionagi import Branch, Session
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.protocols.types import EventStatus
from lionagi.session.signal import NodeCompleted, NodeFailed
from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.engines import PlanningEngine
from lionhub.orchestration.runs import RunDir
from lionhub.serve.cli.orchestrate import fanout as fanout_module
from lionhub.serve.cli.orchestrate._orchestration import OrchestrationEnv
from lionhub.serve.cli.orchestrate.fanout import (
    FAILED_SYNTHESIS_MARKER,
    FAILED_WORKER_MARKER,
)
from tests._fanout_test_support import _completed as _completed
from tests._fanout_test_support import _failed as _failed
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url


def _fanout_env(tmp_path) -> tuple[OrchestrationEnv, RunDir, Session]:
    orchestrator = Branch(name="orchestrator")
    session = Session(default_branch=orchestrator)
    run = RunDir(
        run_id="fanout-run",
        state_root=tmp_path / "state",
        artifact_root=tmp_path / "artifacts",
    )
    run.ensure_state_dirs()
    run.ensure_artifact_root()
    env = OrchestrationEnv(
        run=run,
        session=session,
        orc_branch=orchestrator,
        builder=OperationGraphBuilder(),
        orc_profile=None,
        orc_profile_name=None,
        default_model_spec="codex/model",
        bare=False,
        effort=None,
        theme=None,
        yolo=False,
        bypass=False,
        verbose=False,
        fast=False,
        cwd=None,
    )
    return env, run, session


def _wire_fanout(monkeypatch, env, assignments, run_dag, warnings=None, progress=None):
    """Stub the orchestration seams around `_run_fanout` the way the artifact
    durability tests do, leaving the code under test — signal observation,
    result assembly, terminal-status resolution — real."""

    async def build_worker(env, *, explicit_name, **kwargs):
        branch = Branch(name=explicit_name)
        env.session.include_branches(branch)
        if env._live_persist is not None:
            fanout_module.register_branch_hook(env._live_persist, branch)
        return branch, "codex/model", None, False

    engine_run = type("EngineRunStub", (), {"run_dag": staticmethod(run_dag)})()
    monkeypatch.setattr(fanout_module, "setup_orchestration", AsyncMock(return_value=env))
    monkeypatch.setattr(fanout_module, "start_live_persist", AsyncMock())
    stop_persist = AsyncMock(side_effect=lambda env, status: status)
    monkeypatch.setattr(fanout_module, "stop_live_persist", stop_persist)
    monkeypatch.setattr(fanout_module, "plan", AsyncMock(return_value=assignments))
    monkeypatch.setattr(fanout_module, "available_roles", lambda: ["worker"])
    monkeypatch.setattr(fanout_module, "role_roster", lambda model: "worker")
    monkeypatch.setattr(fanout_module, "build_worker_branch", build_worker)
    monkeypatch.setattr(fanout_module, "finalize_orchestration", lambda *args, **kwargs: None)
    if warnings is not None:
        monkeypatch.setattr(fanout_module, "warn", warnings.append, raising=False)
    if progress is not None:
        monkeypatch.setattr(fanout_module, "progress", progress.append)
    monkeypatch.setattr(PlanningEngine, "new_run", lambda self, **kwargs: engine_run)
    return stop_persist


def _one_fails_one_completes(session):
    """A run_dag stub: on the worker pass the first leg fails and the second
    completes. Synthesis goes through run_dag as well, so a second call gets the
    graph with the synthesis node appended and completes that. ``passes`` records
    one entry per call, which is how a test tells the two phases apart."""
    passes: list = []
    pass_kwargs: list = []
    pass_node_ids: list = []

    async def run_dag(graph, **kwargs):
        passes.append(graph)
        pass_kwargs.append(dict(kwargs))
        nodes = list(graph.internal_nodes.values())
        # Snapshot the ids now: get_graph() hands back the builder's live graph,
        # so a later read of `passes[0]` sees the synthesis node too and would
        # describe the worker pass as having run work it had not yet been given.
        pass_node_ids.append({str(n.id) for n in nodes})
        if len(passes) == 1:
            emits = [
                _failed(session, nodes[0]),
                _completed(session, nodes[1], "worker 2 result"),
            ]
            await asyncio.gather(*emits, return_exceptions=True)
            return {"operation_results": {nodes[1].id: "worker 2 result"}}
        synth = nodes[-1]
        await asyncio.gather(
            _completed(session, synth, "synthesis result", name="synthesis"),
            return_exceptions=True,
        )
        return {"operation_results": {synth.id: "synthesis result"}}

    run_dag.passes = passes
    run_dag.pass_kwargs = pass_kwargs
    run_dag.pass_node_ids = pass_node_ids
    return run_dag


def _workers_then_synthesis(session, synthesis_response: str, *, assistant_text: str | None = None):
    """Complete every worker on pass one and return *synthesis_response* on pass two."""
    passes: list = []

    async def run_dag(graph, **kwargs):
        passes.append(graph)
        nodes = list(graph.internal_nodes.values())
        if len(passes) == 1:
            operation_results = {}
            emits = []
            for number, node in enumerate(nodes, start=1):
                response = f"worker {number} result"
                operation_results[node.id] = response
                emits.append(_completed(session, node, response))
            await asyncio.gather(*emits, return_exceptions=True)
            return {"operation_results": operation_results}
        synth = nodes[-1]
        if assistant_text is not None:
            session.branches[synth.branch_id].msgs.add_message(assistant_response=assistant_text)
        await asyncio.gather(
            _completed(session, synth, synthesis_response, name="synthesis"),
            return_exceptions=True,
        )
        return {"operation_results": {synth.id: synthesis_response}}

    run_dag.passes = passes
    return run_dag


@pytest.mark.parametrize("missing", ["ensure", "branch_id"])
async def test_fanout_skips_an_observation_without_branch_registration(missing, caplog):
    from lionhub.orchestration.runs import _flush_fanout_windows

    ensure = AsyncMock()
    partial = {"branch_id": "unregistered", "ensure": ensure, "started_at": 10.0}
    del partial[missing]
    worker = {"branch_id": "worker", "ensure": ensure, "started_at": 11.0}
    db = AsyncMock()
    ctx = {"db": db, "fanout_windows": {"first": partial, "second": worker}}
    committed = []

    with caplog.at_level(logging.DEBUG, logger="lionagi.cli"):
        await _flush_fanout_windows(ctx, committed)
        await _flush_fanout_windows(ctx, committed)

    ensure.assert_awaited_once_with(committed)
    db.update_branch.assert_awaited_once_with("worker", started_at=11.0)
    db.finalize_branch.assert_not_awaited()
    assert committed == ["update_branch"]
    message = "Skipping observed fanout worker times without branch registration"
    assert caplog.record_tuples.count(("lionagi.cli", logging.DEBUG, message)) == 1


async def test_fanout_persists_the_next_worker_when_the_first_row_cannot_be_ensured(
    temp_db_path_without_url,
):
    from lionhub.orchestration.runs import _flush_fanout_windows
    from lionhub.state.db import StateDB
    from tests._state_seed import seed_progression_session

    problem = RuntimeError("could not create the first row")
    first = AsyncMock(side_effect=problem)
    async with StateDB(temp_db_path_without_url) as db:
        await seed_progression_session(
            db,
            id="run",
            progression_id="run-progress",
            invocation_kind="fanout",
            status="running",
            started_at=1.0,
        )

        async def ensure_second(committed):
            await db.create_progression("worker-progress")
            await db.create_branch(
                {"id": "second", "session_id": "run", "progression_id": "worker-progress"}
            )

        windows = {
            "one": {"branch_id": "first", "ensure": first, "started_at": 10.0},
            "two": {
                "branch_id": "second",
                "ensure": ensure_second,
                "started_at": 11.0,
                "ended_at": 14.0,
                "status": "completed",
            },
        }
        ctx = {"db": db, "fanout_windows": windows}
        committed = []
        with pytest.raises(RuntimeError) as raised:
            await _flush_fanout_windows(ctx, committed)
        assert raised.value is problem
        await _flush_fanout_windows(ctx, committed)
        first.assert_awaited_once_with(committed)
        assert committed == ["update_branch", "finalize_branch"]

    async with StateDB(temp_db_path_without_url) as reopened:
        row = await reopened.get_branch("second")
        assert row is not None
        assert (row["started_at"], row["ended_at"], row["status"]) == (11.0, 14.0, "completed")


@pytest.mark.parametrize("operation", ["update_branch", "finalize_branch"])
async def test_fanout_worker_write_failure_does_not_drop_later_times(operation):
    from lionhub.orchestration.runs import _flush_fanout_windows

    db = AsyncMock()
    error = ValueError("first write failed")
    getattr(db, operation).side_effect = [error, None]
    windows = {
        name: {
            "branch_id": name,
            "ensure": AsyncMock(),
            "started_at": at,
            "ended_at": at + 2,
            "status": "failed",
        }
        for name, at in (("first", 1.0), ("second", 4.0))
    }
    committed = []
    with pytest.raises(ValueError) as raised:
        await _flush_fanout_windows({"db": db, "fanout_windows": windows}, committed)
    assert raised.value is error
    db.update_branch.assert_awaited_with("second", started_at=4.0)
    db.finalize_branch.assert_awaited_with("second", status="failed", ended_at=6.0)
    earlier = ["update_branch"] if operation == "finalize_branch" else []
    assert committed == [*earlier, "update_branch", "finalize_branch"]


@pytest.mark.parametrize("cancelled", [False, True])
async def test_fanout_stops_on_store_refusal_or_cancellation(cancelled):
    from lionhub.orchestration.runs import _flush_fanout_windows
    from lionhub.state.compat import StateCompatibilityRefused

    refusal = StateCompatibilityRefused("create_branch", "profile", "outside profile")
    error = asyncio.CancelledError() if cancelled else ExceptionGroup("refused", [refusal])
    second = AsyncMock()
    windows = {
        "one": {"branch_id": "first", "ensure": AsyncMock(side_effect=error), "started_at": 1.0},
        "two": {"branch_id": "second", "ensure": second, "started_at": 2.0},
    }
    with pytest.raises(type(error)) as raised:
        await _flush_fanout_windows({"db": AsyncMock(), "fanout_windows": windows}, [])
    assert raised.value is error
    second.assert_not_awaited()


async def test_fanout_teardown_recognizes_a_store_failure_after_an_unrelated_error():
    import sqlite3

    from lionhub.orchestration.runs import teardown_persist

    db = AsyncMock()
    db.get_session.return_value = {"status": "running"}
    store_error = sqlite3.OperationalError("write failed")
    windows = {
        name: {"branch_id": name, "ensure": AsyncMock(side_effect=error), "started_at": 1.0}
        for name, error in (("one", ValueError("bad row")), ("two", store_error))
    }
    ctx = {"db": db, "fanout_windows": windows, "session_id": "run", "shared_db_registered": False}
    assert await teardown_persist(ctx) == "running"
    assert ctx["teardown_store_error"] is store_error
    db.close.assert_awaited_once()


@pytest.mark.parametrize("run_status", ["failed", "cancelled"])
async def test_fanout_keeps_each_workers_observed_times(
    tmp_path, monkeypatch: pytest.MonkeyPatch, temp_db_path_without_url, run_status
):
    from lionagi.protocols.messages.manager import MessageManager
    from lionagi.session.signal import NodeCancelled, NodeStarted
    from lionhub.serve.cli.orchestrate._orchestration import start_live_persist, stop_live_persist
    from lionhub.state.db import StateDB

    env, _, session = _fanout_env(tmp_path)
    assignments = [TaskAssignment(task=str(i), assignee="worker") for i in range(6)]
    ids: list[str] = []

    async def run_dag(graph, **kwargs):
        nodes = list(graph.internal_nodes.values())
        ids.extend(str(node.branch_id) for node in nodes)
        ctx = env._live_persist
        handlers = {str(branch.id): handle for branch, handle in ctx["hooks"]}

        async def emit(event, worker, at):
            # An identical name on every event cannot identify its worker.
            await session.emit(event(op_id=str(nodes[worker].id), name="worker", created_at=at))

        await emit(NodeStarted, 0, 10.0)
        await emit(NodeStarted, 1, 11.0)
        await emit(NodeStarted, 0, 12.0)
        await emit(NodeStarted, 2, 13.0)
        await emit(NodeStarted, 3, 14.0)
        assert await ctx["db"].get_branch(ids[0]) is None
        await handlers[ids[0]](
            MessageManager.create_instruction(instruction="work", sender="u", recipient=ids[0])
        )
        await emit(NodeFailed, 1, 15.0)  # No message ever arrives.
        await emit(NodeCompleted, 0, 16.0)
        await emit(NodeCancelled, 2, 17.0)
        await emit(NodeCancelled, 4, 18.0)  # Never started.
        await emit(NodeCancelled, 0, 19.0)
        await emit(NodeStarted, 1, 20.0)
        await session.emit(NodeStarted(op_id="unknown", name="worker", created_at=21.0))
        return {"operation_results": {nodes[0].id: "saved"}}

    _wire_fanout(monkeypatch, env, assignments, run_dag)
    await start_live_persist(env, invocation_kind="fanout")
    try:
        await fanout_module._run_fanout_inner("codex/model", "work", env=env, num_workers=6)
    finally:
        await stop_live_persist(env, status=run_status)

    async with StateDB(temp_db_path_without_url) as db:
        assert not await db.finalize_branch(ids[0], status="failed", ended_at=22.0)
        rows = {row["id"]: row for row in await db.list_branches(str(session.id))}
    assert set(rows) == set(ids[:5])  # The sixth worker had no signal and no message.
    first, second, cancelled, interrupted, queued = (rows[bid] for bid in ids[:5])

    def window(row):
        return row["started_at"], row["ended_at"], row["status"]

    assert window(first) == (10.0, 16.0, "completed")
    assert window(second) == (11.0, 15.0, "failed")
    assert first["started_at"] < second["started_at"] < second["ended_at"] < first["ended_at"]
    assert window(cancelled) == (13.0, 17.0, "cancelled")
    assert window(queued) == (None, 18.0, "cancelled")
    assert interrupted["status"] == run_status and interrupted["started_at"] == 14.0
    assert interrupted["ended_at"] is not None


async def test_a_failed_worker_flips_terminal_status_and_renders_its_marker(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    env, run, session = _fanout_env(tmp_path)
    assignments = [
        TaskAssignment(task="first", assignee="worker"),
        TaskAssignment(task="second", assignee="worker"),
    ]
    warnings: list[str] = []
    stop_persist = _wire_fanout(
        monkeypatch, env, assignments, _one_fails_one_completes(session), warnings=warnings
    )

    output, terminal_status = await fanout_module._run_fanout("codex/model", "work", num_workers=2)

    # The failed leg is a failure at every surface: status, render, warning.
    assert terminal_status == "failed"
    stop_persist.assert_awaited_once_with(env, status="failed")
    assert FAILED_WORKER_MARKER in output
    assert "worker 2 result" in output
    assert "(no response)" not in output
    assert any("Worker 1 failed" in message for message in warnings)


async def test_a_failed_worker_is_excluded_from_the_synthesis_context(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    env, run, session = _fanout_env(tmp_path)
    assignments = [
        TaskAssignment(task="first", assignee="worker"),
        TaskAssignment(task="second", assignee="worker"),
    ]
    run_dag = _one_fails_one_completes(session)
    _wire_fanout(monkeypatch, env, assignments, run_dag)

    added_contexts: list = []
    original_add = env.builder.add_operation

    def capture_add(operation, **kwargs):
        added_contexts.append(kwargs.get("context"))
        return original_add(operation, **kwargs)

    monkeypatch.setattr(env.builder, "add_operation", capture_add)

    await fanout_module._run_fanout("codex/model", "work", num_workers=2, with_synthesis=True)

    # The synthesis operation is added last; its context must carry the real
    # result and not the failed leg's marker.
    synthesis_context = added_contexts[-1]
    assert synthesis_context == ["worker 2 result"]
    # Both phases execute through the engine, so synthesis is a second pass.
    assert len(run_dag.passes) == 2
    # That second pass re-runs the worker nodes' graph, so it must name them as
    # already-run. Signalling them again would record their work twice, and a
    # resume rebuilt from the replayed terminal events would treat it as real.
    worker_ids = run_dag.pass_node_ids[0]
    assert worker_ids, "control: the worker pass must have had nodes to skip"
    assert run_dag.pass_kwargs[1]["skip_signal_ops"] == worker_ids
    # ...and the synthesis node itself is not skipped, or the run's own
    # synthesis would leave no trace.
    synth_ids = run_dag.pass_node_ids[1] - run_dag.pass_kwargs[1]["skip_signal_ops"]
    assert len(synth_ids) == 1


async def test_all_workers_failed_skips_synthesis_and_says_why(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    env, run, session = _fanout_env(tmp_path)
    assignments = [
        TaskAssignment(task="first", assignee="worker"),
        TaskAssignment(task="second", assignee="worker"),
    ]

    passes: list = []

    async def run_dag(graph, **kwargs):
        passes.append(graph)
        emits = [_failed(session, node) for node in graph.internal_nodes.values()]
        await asyncio.gather(*emits, return_exceptions=True)
        return {"operation_results": {}}

    warnings: list[str] = []
    _wire_fanout(monkeypatch, env, assignments, run_dag, warnings=warnings)

    output, terminal_status = await fanout_module._run_fanout(
        "codex/model", "work", num_workers=2, with_synthesis=True
    )

    assert terminal_status == "failed"
    # Synthesis is skipped, so the worker pass is the only pass. Counting passes
    # is what makes this a real assertion: synthesis executes through the same
    # run_dag seam as the workers, so a second pass would mean it ran anyway.
    assert len(passes) == 1
    assert any("Every worker failed" in message for message in warnings)
    assert output.count(FAILED_WORKER_MARKER) == 2


async def test_a_failed_synthesis_is_marked_as_failed_not_as_empty(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    env, run, session = _fanout_env(tmp_path)
    assignments = [
        TaskAssignment(task="first", assignee="worker"),
        TaskAssignment(task="second", assignee="worker"),
    ]

    # The synthesis pass runs the real engine, so the failure signal this test
    # reads is emitted by production code rather than injected here. Take the
    # run before `new_run` is stubbed out for the worker pass.
    real_run = PlanningEngine().new_run(session=session)
    passes: list = []

    async def run_dag(graph, **kwargs):
        passes.append(graph)
        if len(passes) > 1:
            return await real_run.run_dag(graph, **kwargs)
        operation_results = {}
        emits = []
        for number, node in enumerate(graph.internal_nodes.values(), start=1):
            response = f"worker {number} result"
            operation_results[node.id] = response
            emits.append(_completed(session, node, response))
        await asyncio.gather(*emits, return_exceptions=True)
        return {"operation_results": operation_results}

    _wire_fanout(monkeypatch, env, assignments, run_dag)

    # Fail the synthesis operation itself. Nothing here emits a signal: getting
    # that outcome to the observer is the job of the engine's signal bridge,
    # which is the thing under test.
    async def failing_operate(self, *args, **kwargs):
        raise RuntimeError("synthesis model unavailable")

    monkeypatch.setattr(Branch, "operate", failing_operate)

    output, terminal_status = await fanout_module._run_fanout(
        "codex/model", "work", num_workers=2, with_synthesis=True
    )

    # The workers all succeeded; only the synthesis leg failed. The run must
    # not read as completed, and the synthesis must not read as merely empty.
    assert terminal_status == "failed"
    assert FAILED_SYNTHESIS_MARKER in output
    assert "(no response)" not in output
    # And it got there through the engine, whose signal bridge is the only thing
    # that can carry a synthesis failure to the observer above.
    assert len(passes) == 2


async def test_assignment_shaped_synthesis_fails_the_run_and_artifact(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    env, run, session = _fanout_env(tmp_path)
    assignments = [TaskAssignment(task="first", assignee="worker")]
    assignment_json = (
        '```json\n{"assignments":[{"task":"write the answer",'
        '"assignee":"synthesizer","depends_on":[]}]}\n```'
    )
    warnings: list[str] = []
    _wire_fanout(
        monkeypatch,
        env,
        assignments,
        _workers_then_synthesis(session, assignment_json),
        warnings=warnings,
    )

    output, terminal_status = await fanout_module._run_fanout(
        "codex/model", "work", num_workers=1, with_synthesis=True
    )

    assert terminal_status == "failed"
    assert FAILED_SYNTHESIS_MARKER in output
    assert run.synthesis_path.read_text() == FAILED_SYNTHESIS_MARKER
    assert any("assignment" in message.lower() for message in warnings)


async def test_a_link_under_a_worker_or_synthesis_artifact_name_is_replaced(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A worker may be able to write the artifact directory: a link it left under a worker
    or the synthesis artifact's name is replaced, and what it points at is kept."""
    env, run, session = _fanout_env(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    for victim in ("worker-victim", "synthesis-victim"):
        (outside / victim).write_text("kept")
    (run.artifact_root / "worker_1.md").symlink_to(outside / "worker-victim")
    run.synthesis_path.symlink_to(outside / "synthesis-victim")
    assignments = [TaskAssignment(task="first", assignee="worker")]
    _wire_fanout(monkeypatch, env, assignments, _workers_then_synthesis(session, "the answer"))

    await fanout_module._run_fanout("codex/model", "work", num_workers=1, with_synthesis=True)

    for name in ("worker_1.md", "synthesis.md"):
        assert not (run.artifact_root / name).is_symlink()
        assert (run.artifact_root / name).read_text()
    assert sorted(p.name for p in outside.iterdir()) == ["synthesis-victim", "worker-victim"]
    assert all(
        (outside / name).read_text() == "kept" for name in ("synthesis-victim", "worker-victim")
    )


@pytest.mark.parametrize(
    ("with_synthesis", "synthesis_result", "assistant_text", "expected"),
    [
        pytest.param(
            True, "result", "Final synthesis text", "Final synthesis text", id="synthesis"
        ),
        pytest.param(False, "result", "Final synthesis text", None, id="workers-only"),
        pytest.param(True, "result", None, None, id="no-assistant-message"),
        pytest.param(
            True,
            '{"assignments":[{"task":"plan instead","assignee":"worker"}]}',
            "Rejected synthesis text",
            None,
            id="rejected-synthesis",
        ),
    ],
)
async def test_fanout_notify_reads_only_an_accepted_synthesis_response(
    tmp_path, monkeypatch, with_synthesis, synthesis_result, assistant_text, expected
):
    env, run, session = _fanout_env(tmp_path)
    env.orc_branch.msgs.add_message(assistant_response="The planner is working.")
    _wire_fanout(
        monkeypatch,
        env,
        [TaskAssignment(task="first", assignee="worker")],
        _workers_then_synthesis(session, synthesis_result, assistant_text=assistant_text),
    )
    registered = {}
    delivered = []

    def register(**kwargs):
        registered.update(kwargs)
        return "fanout-notifier"

    async def terminalize(env, status):
        delivered.append(registered["final_response"]())
        return status

    monkeypatch.setattr(fanout_module, "register_flow_notify_scope", register)
    monkeypatch.setattr(fanout_module, "stop_live_persist", terminalize)

    await fanout_module._run_fanout(
        "codex/model", "work", num_workers=1, with_synthesis=with_synthesis, notify="notify-hook"
    )

    assert registered["run"] is run
    assert delivered == [expected]


async def test_synthesis_uses_a_fresh_branch_not_the_planner_branch(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    env, _, session = _fanout_env(tmp_path)
    assignments = [TaskAssignment(task="first", assignee="worker")]
    _wire_fanout(
        monkeypatch,
        env,
        assignments,
        _workers_then_synthesis(session, "integrated result"),
    )
    synthesis_branches: list[Branch] = []
    original_add = env.builder.add_operation

    def capture_add(operation, **kwargs):
        if kwargs.get("instruction") == "integrate these results":
            synthesis_branches.append(kwargs["branch"])
        return original_add(operation, **kwargs)

    monkeypatch.setattr(env.builder, "add_operation", capture_add)

    await fanout_module._run_fanout(
        "codex/model",
        "work",
        num_workers=1,
        with_synthesis=True,
        synthesis_prompt="integrate these results",
    )

    assert len(synthesis_branches) == 1
    assert synthesis_branches[0] is not env.orc_branch


async def test_the_synthesis_leg_is_named_past_a_worker_holding_its_name(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    env, _, session = _fanout_env(tmp_path)
    assignments = [TaskAssignment(task="first", assignee="synthesis")]
    _wire_fanout(
        monkeypatch,
        env,
        assignments,
        _workers_then_synthesis(session, "integrated result"),
    )
    synthesis_nodes: list[tuple[str | None, str]] = []
    original_add = env.builder.add_operation

    def capture_add(operation, **kwargs):
        if kwargs.get("instruction") == "integrate these results":
            synthesis_nodes.append((kwargs.get("node_id"), kwargs["branch"].name))
        return original_add(operation, **kwargs)

    monkeypatch.setattr(env.builder, "add_operation", capture_add)

    await fanout_module._run_fanout(
        "codex/model",
        "work",
        num_workers=1,
        with_synthesis=True,
        synthesis_prompt="integrate these results",
    )

    # The node's reference id names its queued signal and the branch name its
    # started and terminal ones; both are the leg's own name, not the worker's.
    assert synthesis_nodes == [("synthesis-2", "synthesis-2")]


async def test_profile_routed_synthesis_label_uses_the_resolved_default_model(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    env, _, session = _fanout_env(tmp_path)
    assignments = [TaskAssignment(task="first", assignee="worker")]
    progress_messages: list[str] = []
    _wire_fanout(
        monkeypatch,
        env,
        assignments,
        _workers_then_synthesis(session, "integrated result"),
        progress=progress_messages,
    )

    await fanout_module._run_fanout("", "work", num_workers=1, with_synthesis=True)

    assert any(message == "Phase 3: Synthesis [codex/model]..." for message in progress_messages)
