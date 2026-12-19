# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Backend end-to-end test for the Studio workflow execution bridge (slice 1).

Builds a small WorkflowDef (input -> chat -> engine, with one conditioned
edge), runs it through the real compile -> Session.flow -> persist vertical,
and asserts it produces a real run whose node_metadata.early_graph carries
the authored node ids and edges (the data get_session()["graph"] reads).
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from lionhub_tests.state.conftest import pg_url as pg_url

import lionhub.state.db as state_db_mod
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url

aiosqlite = pytest.importorskip("aiosqlite", reason="aiosqlite not installed")
pytest.importorskip("fastapi", reason="studio extra not installed")


def _spec() -> dict[str, Any]:
    return {
        "version": 1,
        "nodes": [
            {"id": "in", "kind": "input", "label": "Input", "pos": {"x": 0, "y": 0}},
            {
                "id": "chat1",
                "kind": "chat",
                "label": "Draft",
                "pos": {"x": 150, "y": 0},
                "config": {"prompt": "Draft a summary."},
            },
            {
                "id": "eng1",
                "kind": "engine",
                "label": "Research",
                "pos": {"x": 300, "y": 0},
                "config": {"engine_def_id": "PLACEHOLDER"},
            },
        ],
        "edges": [
            {"id": "e1", "from": "in", "to": "chat1"},
            {"id": "e2", "from": "chat1", "to": "eng1", "condition": "result != None"},
        ],
        "inputs": ["topic"],
        "outputs": ["summary"],
    }


class _FakeEngine:
    """Stand-in for a real Engine (research/review/coding/...) — no network calls."""

    calls: list[dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def run(self, spec_input: str, *, session: Any = None, **kwargs: Any) -> dict[str, Any]:
        _FakeEngine.calls.append({"spec_input": spec_input, "kwargs": kwargs})
        return {"echo": spec_input}


class _AllAgentsFailedFakeEngine:
    """Stand-in for an Engine whose every sub-agent terminally errored (e.g.
    missing API key) — sets the same diagnostics EngineRun/Engine.run() would
    after a real all-agent-failed run, without any network calls."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def run(self, spec_input: str, *, session: Any = None, **kwargs: Any) -> str:
        self._agent_errors = ["worker-1: API key is required", "worker-2: API key is required"]
        self._total_agent_failure = True
        self._last_run_id = "engine-span-all-failed"
        return ""


def _mock_chat_branch(name: str = "workflow-default"):
    """Branch whose chat_model is mocked — copies the convention already
    established in tests/operations/test_edge_conditions_tdd.py."""
    from lionagi.protocols.generic.event import EventStatus
    from lionagi.session.branch import Branch
    from lionagi.testing import LionAGIMockFactory

    branch = Branch(user="test_user", name=name)

    async def _fake_invoke(**kwargs):
        return LionAGIMockFactory.create_api_calling_mock(
            response_data="go",
            status=EventStatus.COMPLETED,
            model="gpt-4-mini",
        )

    mock_chat_model = LionAGIMockFactory.create_mocked_imodel(
        provider="openai", model="gpt-4-mini", response="overridden-below"
    )
    mock_chat_model.invoke = AsyncMock(side_effect=_fake_invoke)
    branch.chat_model = mock_chat_model
    return branch


@pytest.fixture
def patched_env(tmp_path: Path, monkeypatch):
    import lionagi_studio.services.engine_defs as engine_defs_svc
    import lionagi_studio.services.workflow_defs as wf_svc
    import lionhub.state.db as db_mod

    db_path = tmp_path / "state.db"
    monkeypatch.setattr(db_mod, "DEFAULT_DB_PATH", db_path)
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", db_path)
    # sessions.py freezes `_DB = str(DEFAULT_DB_PATH)` at import time (module
    # constant, not re-read per call) — both attrs need patching, matching the
    # convention already established in test_admin.py.

    import lionhub.orchestration.engine_definitions as cli_engine

    monkeypatch.setitem(
        cli_engine.KIND_META,
        "research",
        {
            **cli_engine.KIND_META["research"],
            "cls_path": ("lionagi_studio_tests.server.test_workflow_run", "_FakeEngine"),
        },
    )
    monkeypatch.setitem(
        cli_engine.KIND_META,
        "coding",
        {
            **cli_engine.KIND_META["coding"],
            "cls_path": ("lionagi_studio_tests.server.test_workflow_run", "_FakeEngine"),
        },
    )
    return wf_svc, engine_defs_svc


async def test_workflow_run_end_to_end(patched_env):
    wf_svc, engine_defs_svc = patched_env
    _FakeEngine.calls = []

    engine_def = await engine_defs_svc.create_engine_def(
        {"name": "research-eng", "kind": "research"}
    )

    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    created = await wf_svc.create_workflow_def({"name": "e2e-flow", "spec_json": spec})
    def_id = created["id"]

    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    mock_branch = _mock_chat_branch()
    session = Session(default_branch=mock_branch)

    result = await run_workflow_def(def_id, {"topic": "GQA"}, _session=session)

    assert result["status"] == "completed"
    assert len(_FakeEngine.calls) == 1
    assert _FakeEngine.calls[0]["spec_input"]  # the chat node's result flowed into the engine

    run_id = result["run_id"]
    assert run_id == str(session.id)

    from lionhub.serve.daemon.services.sessions import get_session

    session_row = await get_session(run_id)
    assert session_row is not None
    assert session_row["status"] == "completed"
    assert session_row["invocation_kind"] == "flow"

    graph = session_row["graph"]
    assert graph is not None, "node_metadata.early_graph must render through get_session()['graph']"
    node_ids = {n["id"] for n in graph["nodes"]}
    assert node_ids == {"in", "chat1", "eng1"}  # the AUTHORED ids, not internal Operation UUIDs

    edges_by_id = {e["id"]: e for e in graph["edges"]}
    assert set(edges_by_id) == {"e1", "e2"}
    assert edges_by_id["e2"]["condition"] == "result != None"
    assert edges_by_id["e2"]["mode"] == "code"


async def test_current_workflow_response_names_session_as_run_and_keeps_request_status(
    patched_env, monkeypatch, temp_db_path_without_url
):
    """ADR-0123 row 4. Generate the completed fixture with a real workflow and a stub model.

    The redacted fixture retains only generated Session keys and lifecycle fields for
    comparison. The stub's messages, user and local paths stay in the temporary store.
    """
    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def
    from lionhub.serve.daemon.services.runs import get_run
    from lionhub.state.db import StateDB
    from lionhub.state.reasons import RunReasons

    workflows, _ = patched_env
    spec = {"version": 1, "nodes": [_spec()["nodes"][1]], "edges": []}
    definition = await workflows.create_workflow_def({"name": "one-chat", "spec_json": spec})
    completed_session = Session(default_branch=_mock_chat_branch())
    completed = await run_workflow_def(definition["id"], _session=completed_session)
    detail = await get_run(completed["run_id"])
    assert detail is not None
    assert completed["run_id"] == detail["id"] == detail["session_id"] == str(completed_session.id)
    assert detail["run_id"] is None
    assert detail["status"] == completed["status"] == "completed"
    assert isinstance(detail["started_at"], float)
    assert isinstance(detail["finished_at"], float)
    assert detail["finished_at"] == detail["ended_at"]

    # A second run exercises divergence by declaring an artifact its stub never produces.
    create_session = StateDB.create_session

    async def create_with_contract(db, row):
        contract = {"expected": [{"id": "report", "path": "report.txt", "required": True}]}
        await create_session(
            db,
            {
                **row,
                "artifacts_path": str(temp_db_path_without_url.parent),
                "artifact_contract_json": contract,
            },
        )

    monkeypatch.setattr(StateDB, "create_session", create_with_contract)
    session = Session(default_branch=_mock_chat_branch())
    response = await run_workflow_def(definition["id"], _session=session)
    async with StateDB() as db:
        stored = await db.get_session(str(session.id))

    assert stored is not None
    assert response["run_id"] == stored["id"] == str(session.id)
    assert stored["run_id"] is None
    assert response["status"] == "completed"
    assert stored["status"] == "failed"
    assert stored["status_reason_code"] == RunReasons.FAILED_MISSING_ARTIFACT


@pytest.mark.parametrize("version", [1, 2], ids=["legacy", "typed"])
async def test_workflow_run_all_agents_failed_reports_failed_not_completed(
    patched_env, monkeypatch, version
):
    """An engine node whose every sub-agent terminally errored (all-auth-failed)
    must surface as an {"error": ...} operation result and a run status of
    'failed', not silently report 'completed' with an empty result."""
    wf_svc, engine_defs_svc = patched_env

    import lionhub.orchestration.engine_definitions as cli_engine

    monkeypatch.setitem(
        cli_engine.KIND_META,
        "research",
        {
            **cli_engine.KIND_META["research"],
            "cls_path": (
                "lionagi_studio_tests.server.test_workflow_run",
                "_AllAgentsFailedFakeEngine",
            ),
        },
    )

    engine_def = await engine_defs_svc.create_engine_def(
        {"name": "all-fail-eng", "kind": "research"}
    )

    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    if version == 2:
        spec.update(
            version=2, inputs={}, outputs={"report": {"from_node": "eng1", "type": "object"}}
        )
        spec["nodes"][2]["config"]["input"] = "GQA"
    created = await wf_svc.create_workflow_def({"name": "all-fail-flow", "spec_json": spec})
    def_id = created["id"]

    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_compile import _WorkflowEngineFailure
    from lionagi_studio.services.workflow_run import run_workflow_def

    recorded_results = []

    class ObservedSession(Session):
        async def flow(self, graph, **kwargs):
            result = await super().flow(graph, **kwargs)
            recorded_results.extend(result["operation_results"].values())
            return result

    session = ObservedSession(default_branch=_mock_chat_branch())
    inputs = {"topic": "GQA"} if version == 1 else None
    result = await run_workflow_def(def_id, inputs, _session=session)

    assert result["status"] == "failed"
    failure = next(
        value for value in recorded_results if isinstance(value, dict) and "engine_span_id" in value
    )
    assert type(failure) is (_WorkflowEngineFailure if version == 2 else dict)
    assert failure["engine_span_id"] == "engine-span-all-failed"
    assert failure["error"].startswith("all 2 sub-agent(s) failed:")
    if version == 2:
        assert result["outputs"] == {"report": None}
    else:
        assert "outputs" not in result

    from lionhub.serve.daemon.services.sessions import get_session

    session_row = await get_session(result["run_id"])
    assert session_row is not None
    assert session_row["status"] == "failed"


async def test_workflow_run_persists_node_lifecycle_signals(patched_env, tmp_path):
    """The authored workflow DAG must emit per-node lifecycle signals.

    run_workflow_def drives session.flow directly (bypassing the engine, the
    usual source of these signals). Without wiring on_progress the run persists
    structure + results but no node-progress rows, so RunDetail/SSE cannot show
    the DAG nodes moving to running/completed. This asserts NodeStarted and
    NodeCompleted rows land in session_signals for every executable node, and
    that their queued signals carry the AUTHORED node ids (reference_id) so the
    animated run-DAG boxes correlate to what the human drew in the designer.
    """
    wf_svc, engine_defs_svc = patched_env
    _FakeEngine.calls = []

    engine_def = await engine_defs_svc.create_engine_def({"name": "sig-eng", "kind": "research"})
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    created = await wf_svc.create_workflow_def({"name": "sig-flow", "spec_json": spec})

    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    session = Session(default_branch=_mock_chat_branch())
    result = await run_workflow_def(created["id"], {"topic": "GQA"}, _session=session)
    assert result["status"] == "completed"

    # Read signals back from a FRESH StateDB connection (the run's own db is
    # closed by teardown) — the same path RunDetail/SSE reads.
    from lionhub.state.db import StateDB

    db = StateDB(tmp_path / "state.db")
    await db.open()
    try:
        signals = await db.get_session_signals_after(str(session.id), 0)
    finally:
        await db.close()

    by_kind: dict[str, set[str]] = {}
    for s in signals:
        by_kind.setdefault(s["kind"], set()).add(s["op_id"])

    # The two executable nodes (chat1, eng1 — the "input" node compiles to no
    # Operation) must each report started AND completed.
    assert "NodeStarted" in by_kind and "NodeCompleted" in by_kind, (
        f"missing lifecycle signals; got kinds {sorted(by_kind)}"
    )
    assert len(by_kind["NodeStarted"]) == 2
    assert by_kind["NodeStarted"] == by_kind["NodeCompleted"], (
        "every started node must also complete"
    )

    # EVERY lifecycle signal — not just queued — must name the authored ids, so
    # a live/SSE consumer can map a started/completed row back to the box the
    # human drew without waiting for the queued row. (The executor names
    # started/completed after the branch; flow_progress_signals overrides it
    # with the node's reference_id.)
    for kind in ("NodeQueued", "NodeStarted", "NodeCompleted"):
        names = {s["payload"].get("name") for s in signals if s["kind"] == kind}
        assert {"chat1", "eng1"} <= names, (
            f"{kind} signals must carry authored node ids; got {names}"
        )


async def test_cancelled_run_is_recorded_as_cancelled(patched_env, monkeypatch):
    """If session.flow is cancelled mid-run (Studio request/task cancelled),
    CancelledError (a BaseException) bypasses the `except Exception` handler.
    The run must be recorded as 'cancelled', not left at the optimistic
    'completed' default, and the cancellation must re-propagate.
    """
    wf_svc, engine_defs_svc = patched_env

    engine_def = await engine_defs_svc.create_engine_def({"name": "cancel-eng", "kind": "research"})
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    created = await wf_svc.create_workflow_def({"name": "cancel-flow", "spec_json": spec})
    def_id = created["id"]

    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    session = Session(default_branch=_mock_chat_branch())

    async def _cancelled_flow(self, *args, **kwargs):
        raise asyncio.CancelledError

    # Session is a pydantic model (no instance-attr assignment); patch the
    # bound method on the class for this test only.
    monkeypatch.setattr(Session, "flow", _cancelled_flow)

    with pytest.raises(asyncio.CancelledError):
        await run_workflow_def(def_id, {"topic": "GQA"}, _session=session)

    from lionhub.serve.daemon.services.sessions import get_session

    row = await get_session(str(session.id))
    assert row is not None
    assert row["status"] == "cancelled"


@pytest.fixture
def unstarted_workflow(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    import lionagi.session.session as session_mod
    import lionagi_studio.services.workflow_run as workflow_run

    constructor = Mock(side_effect=AssertionError("Session created before validation finished"))
    setup = AsyncMock(side_effect=AssertionError("Persistence started before validation finished"))
    monkeypatch.setattr(session_mod, "Session", constructor)
    monkeypatch.setattr(workflow_run, "_setup_run_persist", setup)
    return constructor, setup


async def test_workflow_run_not_found_raises(patched_env, unstarted_workflow):
    from lionagi_studio.services.workflow_run import WorkflowNotFoundError, run_workflow_def

    with pytest.raises(WorkflowNotFoundError):
        await run_workflow_def("does-not-exist")

    constructor, setup = unstarted_workflow
    constructor.assert_not_called()
    setup.assert_not_awaited()


async def test_workflow_run_compile_error_surfaces_node_id(patched_env, unstarted_workflow):
    wf_svc, engine_defs_svc = patched_env
    from lionagi_studio.services.workflow_compile import WorkflowCompileError
    from lionagi_studio.services.workflow_run import run_workflow_def

    engine_def = await engine_defs_svc.create_engine_def({"name": "eng-a", "kind": "research"})
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    spec["edges"][1]["condition"] = "__import__('os')"
    created = await wf_svc.create_workflow_def({"name": "bad-cond-flow", "spec_json": spec})

    with pytest.raises(WorkflowCompileError) as exc_info:
        await run_workflow_def(created["id"])
    assert exc_info.value.edge_id == "e2"

    constructor, setup = unstarted_workflow
    constructor.assert_not_called()
    setup.assert_not_awaited()


async def test_run_route_returns_structured_422_on_compile_error(patched_env):
    from fastapi import HTTPException

    wf_svc, engine_defs_svc = patched_env
    from lionagi_studio.services.workflow_defs import RunWorkflowDefRequest, run_workflow_def_route

    engine_def = await engine_defs_svc.create_engine_def({"name": "eng-b", "kind": "research"})
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    spec["edges"][1]["condition"] = "__import__('os')"
    created = await wf_svc.create_workflow_def({"name": "bad-cond-route", "spec_json": spec})

    with pytest.raises(HTTPException) as exc_info:
        await run_workflow_def_route(created["id"], RunWorkflowDefRequest(inputs=None))
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["edge_id"] == "e2"


async def test_workflow_run_bare_chat_model_rejected_at_compile_defense_in_depth(patched_env):
    """A row saved with a bare config.model BEFORE the write-path validation
    existed (or written directly, bypassing it) must still be caught at
    compile time — the write-path check alone is not sufficient defense."""
    wf_svc, engine_defs_svc = patched_env
    from lionagi_studio.services.workflow_compile import WorkflowCompileError
    from lionagi_studio.services.workflow_run import run_workflow_def

    engine_def = await engine_defs_svc.create_engine_def({"name": "eng-c", "kind": "research"})
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    spec["nodes"][1]["config"]["model"] = "gpt-4.1-mini"  # bare — no provider prefix

    import time
    import uuid

    from lionhub.state.db import StateDB

    def_id = uuid.uuid4().hex[:12]
    now = time.time()
    async with StateDB() as db:
        await db.create_workflow_def(
            {
                "id": def_id,
                "name": "legacy-bare-model",
                "description": None,
                "spec_json": spec,
                "created_at": now,
                "updated_at": now,
            }
        )

    with pytest.raises(WorkflowCompileError) as exc_info:
        await run_workflow_def(def_id)
    assert exc_info.value.node_id == "chat1"
    assert "chat1" in str(exc_info.value)

    with pytest.raises(WorkflowCompileError) as checked:
        await run_workflow_def(def_id, _check_only=True)
    assert checked.value.node_id == "chat1"
    assert str(checked.value) == str(exc_info.value)


@pytest.mark.parametrize(
    "version",
    [pytest.param("1", id="string"), pytest.param(3, id="three"), pytest.param(None, id="missing")],
)
async def test_a_direct_run_refuses_a_stored_spec_that_check_run_refuses(
    patched_env, unstarted_workflow, version
):
    """A row written before the current save rules, or straight to the store, is refused by a
    direct run with the reason check-run gives, before a session or its persistence starts."""
    wf_svc, engine_defs_svc = patched_env
    from lionagi_studio.services.workflow_compile import WorkflowCompileError
    from lionagi_studio.services.workflow_run import run_workflow_def

    engine_def = await engine_defs_svc.create_engine_def({"name": "eng-legacy", "kind": "research"})
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    if version is None:
        del spec["version"]
    else:
        spec["version"] = version

    import time
    import uuid

    from lionhub.state.db import StateDB

    def_id = uuid.uuid4().hex[:12]
    now = time.time()
    async with StateDB() as db:
        await db.create_workflow_def(
            {
                "id": def_id,
                "name": "legacy-version",
                "description": None,
                "spec_json": spec,
                "created_at": now,
                "updated_at": now,
            }
        )

    with pytest.raises(WorkflowCompileError) as checked:
        await run_workflow_def(def_id, _check_only=True)
    with pytest.raises(WorkflowCompileError) as ran:
        await run_workflow_def(def_id)
    assert "spec_json.version must be 1 or 2" in str(checked.value)
    assert str(ran.value) == str(checked.value)

    constructor, setup = unstarted_workflow
    constructor.assert_not_called()
    setup.assert_not_awaited()


async def test_a_direct_run_refuses_a_workflow_with_no_executable_node(
    patched_env, unstarted_workflow
):
    wf_svc, _engine_defs_svc = patched_env
    from lionagi_studio.services.workflow_compile import WorkflowCompileError
    from lionagi_studio.services.workflow_run import run_workflow_def

    spec = {
        "version": 1,
        "nodes": [{"id": "in", "kind": "input", "label": "Input", "pos": {"x": 0, "y": 0}}],
        "edges": [],
        "inputs": ["topic"],
        "outputs": [],
    }
    created = await wf_svc.create_workflow_def({"name": "input-only", "spec_json": spec})

    with pytest.raises(WorkflowCompileError) as checked:
        await run_workflow_def(created["id"], _check_only=True)
    with pytest.raises(WorkflowCompileError) as ran:
        await run_workflow_def(created["id"], {"topic": "unused"})
    assert str(checked.value) == "The workflow has no executable nodes."
    assert str(ran.value) == str(checked.value)

    constructor, setup = unstarted_workflow
    constructor.assert_not_called()
    setup.assert_not_awaited()


# Per-node cwd end-to-end


async def test_workflow_run_node_cwd_reaches_engine_invocation(patched_env, tmp_path):
    """A contained, relative node cwd must resolve to an absolute path under
    base_dir and reach the engine's run(workspace=...) call — the actual
    provider seam (make_engine_operation._engine_op forwards it as
    run_kwargs['workspace'] for coding engine nodes)."""
    wf_svc, engine_defs_svc = patched_env
    _FakeEngine.calls = []

    sub = tmp_path / "worktree"
    sub.mkdir()

    engine_def = await engine_defs_svc.create_engine_def(
        {"name": "coding-eng", "kind": "coding", "options": {"test_cmd": "pytest"}}
    )
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    spec["nodes"][2]["config"]["cwd"] = "worktree"
    created = await wf_svc.create_workflow_def({"name": "cwd-flow", "spec_json": spec})

    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    session = Session(default_branch=_mock_chat_branch())
    result = await run_workflow_def(
        created["id"], {"topic": "GQA"}, base_dir=str(tmp_path), _session=session
    )

    assert result["status"] == "completed"
    assert len(_FakeEngine.calls) == 1
    assert _FakeEngine.calls[0]["kwargs"]["workspace"] == str(sub.resolve())


def test_real_coding_engine_run_accepts_compile_invocation_kwargs():
    """The compile layer invokes every engine as run(spec, session=...,
    on_branch_created=..., **run_kwargs). The fake engine in these tests
    accepts **kwargs, so it cannot catch a real signature mismatch — bind
    the exact invocation shape against the real CodingEngine.run signature."""
    import inspect

    from lionhub.orchestration.engines.coding import CodingEngine

    sig = inspect.signature(CodingEngine.run)
    sig.bind(
        object(),  # self
        "fix the bug",  # spec
        session=None,
        on_branch_created=None,
        test_cmd="pytest",
        workspace="/tmp/w",
    )


async def test_workflow_run_node_cwd_without_base_dir_rejected(patched_env, tmp_path):
    wf_svc, engine_defs_svc = patched_env

    engine_def = await engine_defs_svc.create_engine_def(
        {"name": "coding-eng-2", "kind": "coding", "options": {"test_cmd": "pytest"}}
    )
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    spec["nodes"][2]["config"]["cwd"] = "worktree"
    created = await wf_svc.create_workflow_def({"name": "cwd-no-basedir-flow", "spec_json": spec})

    from lionagi_studio.services.workflow_compile import WorkflowCompileError
    from lionagi_studio.services.workflow_run import run_workflow_def

    with pytest.raises(WorkflowCompileError) as exc_info:
        await run_workflow_def(created["id"])
    assert exc_info.value.node_id == "eng1"
    assert "base_dir" in str(exc_info.value)


async def test_workflow_run_node_absolute_cwd_outside_base_dir_rejected(patched_env, tmp_path):
    wf_svc, engine_defs_svc = patched_env

    base = tmp_path / "base"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    engine_def = await engine_defs_svc.create_engine_def(
        {"name": "coding-eng-3", "kind": "coding", "options": {"test_cmd": "pytest"}}
    )
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    spec["nodes"][2]["config"]["cwd"] = str(outside)
    created = await wf_svc.create_workflow_def({"name": "cwd-outside-flow", "spec_json": spec})

    from lionagi_studio.services.workflow_compile import WorkflowCompileError
    from lionagi_studio.services.workflow_run import run_workflow_def

    with pytest.raises(WorkflowCompileError) as exc_info:
        await run_workflow_def(created["id"], base_dir=str(base))
    assert exc_info.value.node_id == "eng1"
    assert "escapes" in str(exc_info.value)


async def test_workflow_run_node_absolute_cwd_inside_base_dir_accepted(patched_env, tmp_path):
    wf_svc, engine_defs_svc = patched_env
    _FakeEngine.calls = []

    sub = tmp_path / "worktree"
    sub.mkdir()

    engine_def = await engine_defs_svc.create_engine_def(
        {"name": "coding-eng-4", "kind": "coding", "options": {"test_cmd": "pytest"}}
    )
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    spec["nodes"][2]["config"]["cwd"] = str(sub)
    created = await wf_svc.create_workflow_def({"name": "cwd-abs-inside-flow", "spec_json": spec})

    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    session = Session(default_branch=_mock_chat_branch())
    result = await run_workflow_def(created["id"], base_dir=str(tmp_path), _session=session)

    assert result["status"] == "completed"
    assert _FakeEngine.calls[0]["kwargs"]["workspace"] == str(sub.resolve())


async def test_workflow_run_spec_level_base_dir_rejected(patched_env):
    """Defense in depth: a def row that somehow carries a top-level base_dir
    field (bypassing the write-path check, or written directly) must still be
    caught at compile/run time — see test_workflow_run_bare_chat_model_rejected_at_compile_defense_in_depth
    for the identical precedent with config.model."""
    wf_svc, engine_defs_svc = patched_env

    engine_def = await engine_defs_svc.create_engine_def(
        {"name": "eng-basedir", "kind": "research"}
    )
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    spec["base_dir"] = "/tmp/hostile"

    import time
    import uuid

    from lionhub.state.db import StateDB

    def_id = uuid.uuid4().hex[:12]
    now = time.time()
    async with StateDB() as db:
        await db.create_workflow_def(
            {
                "id": def_id,
                "name": "legacy-spec-base-dir",
                "description": None,
                "spec_json": spec,
                "created_at": now,
                "updated_at": now,
            }
        )

    from lionagi_studio.services.workflow_compile import WorkflowCompileError
    from lionagi_studio.services.workflow_run import run_workflow_def

    with pytest.raises(WorkflowCompileError, match="base_dir"):
        await run_workflow_def(def_id)


async def test_workflow_run_no_cwd_unaffected_with_and_without_base_dir(patched_env, tmp_path):
    """A def with no node cwd anywhere runs exactly as today, whether or not
    the run supplies a base_dir."""
    wf_svc, engine_defs_svc = patched_env
    _FakeEngine.calls = []

    engine_def = await engine_defs_svc.create_engine_def({"name": "no-cwd-eng", "kind": "research"})
    spec = _spec()
    spec["nodes"][2]["config"]["engine_def_id"] = engine_def["id"]
    created = await wf_svc.create_workflow_def({"name": "no-cwd-flow", "spec_json": spec})

    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    session_a = Session(default_branch=_mock_chat_branch())
    result_a = await run_workflow_def(created["id"], {"topic": "GQA"}, _session=session_a)
    assert result_a["status"] == "completed"

    session_b = Session(default_branch=_mock_chat_branch())
    result_b = await run_workflow_def(
        created["id"], {"topic": "GQA"}, base_dir=str(tmp_path), _session=session_b
    )
    assert result_b["status"] == "completed"


async def test_run_route_returns_404_for_missing_def(patched_env):
    from fastapi import HTTPException

    from lionagi_studio.services.workflow_defs import RunWorkflowDefRequest, run_workflow_def_route

    with pytest.raises(HTTPException) as exc_info:
        await run_workflow_def_route("nonexistent", RunWorkflowDefRequest(inputs=None))
    assert exc_info.value.status_code == 404


async def _run_during_edit_and_delete(patched_env, monkeypatch, url):
    from types import SimpleNamespace

    from lionagi.session.session import Session
    from lionagi_studio.services import workflow_run

    monkeypatch.setattr(state_db_mod, "settings", SimpleNamespace(LIONAGI_STATE_DB_URL=url))

    svc, _ = patched_env
    draft = await svc.create_workflow_def({"name": "original"})
    def_id = draft["id"]
    spec = _spec()
    spec["nodes"] = spec["nodes"][:2]
    spec["edges"] = spec["edges"][:1]
    assert await svc.update_workflow_def(def_id, {"spec_json": spec})
    pinned = await svc.get_workflow_def(def_id)
    compile_revision = workflow_run._compile_revision

    async def edit_before_compile(revision, **kwargs):
        assert revision.revision == 2
        # Mutating a decoded graph must never alter the admitted record.
        revision.spec["nodes"].clear()
        assert await svc.update_workflow_def(
            def_id, {"name": "edited", "spec_json": {"version": 1}}
        )
        assert (await svc.get_workflow_def(def_id))["revision"] == 3
        assert await svc.delete_workflow_def(def_id)
        return await compile_revision(revision, **kwargs)

    monkeypatch.setattr(workflow_run, "_compile_revision", edit_before_compile)
    session = Session(default_branch=_mock_chat_branch())
    result = await workflow_run.run_workflow_def(
        def_id, {"topic": "private-runtime-value"}, _session=session
    )
    assert result["status"] == "completed"
    # Check the durable pin on both stores. The daemon's session reader requires a file.
    async with state_db_mod.StateDB(url=url) as db:
        stored = await db.get_session(result["run_id"])
        metadata = stored["node_metadata"]
        assert metadata["workflow_def_id"] == def_id
        assert metadata["workflow_def_name"] == "original"
        assert metadata["workflow_revision"] == 2
        assert metadata["workflow_revision_id"] == pinned["revision_id"]
        assert metadata["workflow_content_hash"] == pinned["content_hash"]
        revision = await db.get_workflow_revision(metadata["workflow_revision_id"])
        assert revision["spec_json"] == spec
        assert "private-runtime-value" not in repr(revision)
    return result["run_id"], def_id, pinned, spec


async def test_postgresql_run_keeps_admitted_revision_after_edit_and_delete(
    patched_env, monkeypatch, pg_url
):
    from uuid import uuid4

    from lionhub_tests.state.conftest import _manage_runner_database, _runner_database_url
    from sqlalchemy.engine import make_url

    url = _runner_database_url(
        make_url(pg_url).set(database="workflow_run"), uuid4().hex[:16], "main"
    )
    assert await _manage_runner_database(pg_url, url, create=True)
    try:
        await _run_during_edit_and_delete(patched_env, monkeypatch, url)
    finally:
        await _manage_runner_database(pg_url, url, create=False)


async def test_admitted_revision_runs_after_concurrent_edit_and_delete(patched_env, monkeypatch):
    from lionhub.serve.daemon.services.sessions import get_session
    from lionhub.state.workflow_revisions import canonical_workflow_json

    svc, _ = patched_env
    run_id, def_id, pinned, spec = await _run_during_edit_and_delete(patched_env, monkeypatch, None)
    detail = await get_session(run_id)
    assert {node["id"] for node in detail["graph"]["nodes"]} == {"in", "chat1"}
    assert detail["workflow_provenance"] == "pinned"
    assert detail["workflow_def_id"] == def_id
    assert detail["workflow_def_name"] == "original"
    assert detail["workflow_revision"] == 2
    assert detail["workflow_revision_id"] == pinned["revision_id"]
    assert detail["workflow_content_hash"] == pinned["content_hash"]
    historical = await svc.get_workflow_def_route(
        detail["workflow_def_id"], revision=detail["workflow_revision"]
    )
    assert historical["id"] == detail["workflow_revision_id"]
    assert historical["spec_json"] == spec
    encoded = canonical_workflow_json(historical["spec_json"]).encode("utf-8")
    assert sha256(encoded).hexdigest() == detail["workflow_content_hash"]
    assert "private-runtime-value" not in repr(historical)
    assert "private-runtime-value" not in repr(detail["graph"])


async def test_engine_edit_changes_execution_without_changing_the_workflow_pin(
    patched_env, temp_db_path_without_url, monkeypatch
):
    from lionagi_studio.services.workflow_run import run_workflow_def
    from lionhub.serve.daemon.services.sessions import get_session

    svc, engines = patched_env
    preset = await engines.create_engine_def(
        {"name": "changeable", "kind": "research", "max_agents": 2}
    )
    spec = _spec()
    spec["nodes"].pop(1)
    spec["nodes"][1]["config"] = {"engine_def_id": preset["id"]}
    spec["edges"] = [{"id": "e1", "from": "in", "to": "eng1"}]
    created = await svc.create_workflow_def({"name": "reuse", "spec_json": spec})
    def_id = created["id"]
    head = await svc.get_workflow_def(def_id)
    limits = []
    original_run = _FakeEngine.run

    async def record_limit(self, *args, **kwargs):
        limits.append(self.kwargs["max_agents"])
        return await original_run(self, *args, **kwargs)

    monkeypatch.setattr(_FakeEngine, "run", record_limit)
    monkeypatch.setattr(_FakeEngine, "calls", [])

    async def launch():
        result = await run_workflow_def(def_id, {"topic": "draft"}, _expected_spec=spec)
        assert result["status"] == "completed"
        return result["run_id"]

    before = await launch()
    assert await engines.update_engine_def(preset["id"], {"max_agents": 3})
    after = await launch()
    assert before != after
    assert limits == [2, 3]
    assert await svc.get_workflow_def(def_id) == head
    for run_id in (before, after):
        detail = await get_session(run_id)
        assert detail["workflow_provenance"] == "pinned"
        assert detail["workflow_revision_id"] == head["revision_id"]
        assert detail["workflow_revision"] == head["revision"]
        assert detail["workflow_content_hash"] == head["content_hash"]
        assert "workflow_profiles" not in detail


async def test_legacy_run_reports_unpinned_without_resolving_head(
    patched_env, temp_db_path_without_url
):
    from lionhub.serve.daemon.services.sessions import get_session
    from lionhub.state.db import StateDB

    svc, _ = patched_env
    workflow = await svc.create_workflow_def({"name": "existing"})
    async with StateDB() as db:
        await db.create_progression("legacy-prog")
        await db.create_session(
            {
                "id": "legacy-session",
                "progression_id": "legacy-prog",
                "created_at": 1,
                "node_metadata": {
                    "workflow_def_id": workflow["id"],
                    "workflow_def_name": "old-name",
                },
            }
        )
    assert await svc.update_workflow_def(workflow["id"], {"spec_json": {"version": 1}})
    assert (await svc.get_workflow_def(workflow["id"]))["revision"] == 2
    detail = await get_session("legacy-session")
    assert detail["workflow_provenance"] == "unpinned"
    assert detail["workflow_revision_id"] is None
    assert detail["workflow_def_name"] == "old-name"
    assert "workflow_revision" not in detail
    assert "workflow_profiles" not in detail
    assert "workflow_content_hash" not in detail


async def test_typed_workflow_renders_only_at_execution_and_selects_authored_output(patched_env):
    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    wf_svc, engine_svc = patched_env
    preset = await engine_svc.create_engine_def({"name": "bound-engine", "kind": "research"})
    definition = _spec()
    definition["version"] = 2
    definition["inputs"] = {"topic": {"type": "string", "required": True}}
    definition["outputs"] = {"selected": {"from_node": "chat1", "type": "string", "required": True}}
    definition["nodes"][1]["config"]["prompt"] = "Review {topic}."
    definition["nodes"][2]["config"].update(engine_def_id=preset["id"], input_from="chat1")
    created = await wf_svc.create_workflow_def({"name": "bound-flow", "spec_json": definition})
    session = Session(default_branch=_mock_chat_branch())
    _FakeEngine.calls = []
    result = await run_workflow_def(created["id"], {"topic": "runtime-payload"}, _session=session)
    assert result == {
        "status": "completed",
        "run_id": str(session.id),
        "outputs": {"selected": "go"},
    }
    assert _FakeEngine.calls[0]["spec_input"] == "go"
    async with state_db_mod.StateDB() as db:
        stored = await db.get_session(str(session.id))
    import json

    early = stored["node_metadata"]
    if isinstance(early, str):
        early = json.loads(early)
    assert early["early_graph"]["bindings"] == {"inputs": ["topic"], "outputs": ["selected"]}
    assert "runtime-payload" not in json.dumps(early)
    assert "Review {topic}." in json.dumps(early)
    assert (await wf_svc.get_workflow_def(created["id"]))["spec_json"] == definition

    definition["outputs"]["selected"]["type"] = "integer"
    await wf_svc.update_workflow_def(created["id"], {"spec_json": definition})
    failed = await run_workflow_def(
        created["id"], {"topic": "again"}, _session=Session(default_branch=_mock_chat_branch())
    )
    assert failed["status"] == "failed"
    assert failed["error"]["node_id"] == "chat1"
    assert "selected" in failed["error"]["error"]
    assert "chat1" in failed["error"]["error"]


@pytest.mark.parametrize(
    ("chosen", "expected"),
    [(False, "false"), (0, "0"), (1.0, "1"), ("", ""), ({"b": 2.0, "a": 1}, '{"a":1,"b":2}')],
)
async def test_typed_engine_uses_only_selected_predecessor(patched_env, chosen, expected):
    from lionagi_studio.services.workflow_compile import make_engine_operation

    engine = make_engine_operation(None)
    _FakeEngine.calls = []
    await engine(
        engine_kind="research",
        context={"distractor_result": "wrong", "selected_result": chosen},
        engine_input_key="selected_result",
    )
    assert _FakeEngine.calls[0]["spec_input"] == expected


@pytest.mark.parametrize("context", [{}, {"selected_result": None}])
async def test_missing_or_null_predecessor_reports_both_nodes(patched_env, context):
    from lionagi_studio.services.workflow_compile import WorkflowCompileError, make_engine_operation

    errors = []
    engine = make_engine_operation(None, on_binding_error=errors.append)
    with pytest.raises(WorkflowCompileError, match="review.*compose") as failure:
        await engine(
            context=context,
            engine_kind="research",
            engine_input_key="selected_result",
            engine_input_nodes=("review", "compose"),
        )
    assert errors == [failure.value]
    assert failure.value.node_id == "compose"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        pytest.param("x" * (256 * 1024 + 1), "262144 characters", id="over-length"),
        pytest.param([["x" * (128 * 1024)], "y" * (128 * 1024 + 1)], "characters", id="strings"),
        pytest.param([0] * (128 * 1024 + 1), "262144 characters", id="encoded-length"),
        pytest.param("33 levels", "depth 32", id="over-depth"),
    ],
)
async def test_an_over_limit_predecessor_result_fails_naming_both_nodes(patched_env, value, reason):
    import json

    from lionagi_studio.services.workflow_compile import WorkflowCompileError, make_engine_operation

    if value == "33 levels":
        value = json.loads("[" * 33 + "]" * 33)
    errors = []
    engine = make_engine_operation(None, on_binding_error=errors.append)
    _FakeEngine.calls = []
    with pytest.raises(
        WorkflowCompileError, match=f"review for engine node compose exceeds .*{reason}"
    ) as failure:
        await engine(
            context={"selected_result": value},
            engine_kind="research",
            engine_input_key="selected_result",
            engine_input_nodes=("review", "compose"),
        )
    assert errors == [failure.value]
    assert failure.value.node_id == "compose"
    assert "xxx" not in str(failure.value)
    assert _FakeEngine.calls == []


async def test_a_predecessor_result_has_no_value_count_limit(patched_env):
    import json

    from lionagi_studio.services.workflow_compile import make_engine_operation

    value = list(range(5000))
    deepest = json.loads("[" * 32 + "]" * 32)
    engine = make_engine_operation(None)
    _FakeEngine.calls = []
    for chosen in (value, deepest):
        await engine(
            engine_kind="research",
            context={"selected_result": chosen},
            engine_input_key="selected_result",
        )
    assert [call["spec_input"] for call in _FakeEngine.calls] == [
        json.dumps(value, separators=(",", ":")),
        "[" * 32 + "]" * 32,
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ([False, 2.0], "[false,2]"),
        ({"z": 1.0, "a": ["[]"]}, '{"a":["[]"],"z":1}'),
        ({"error": "ordinary data"}, '{"error":"ordinary data"}'),
    ],
)
async def test_pinned_run_binds_original_predecessor_or_reports_null(
    patched_env, monkeypatch, value, expected
):
    from lionagi.session.branch import Branch
    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    workflows, engines = patched_env
    preset = await engines.create_engine_def({"name": "empty-source", "kind": "research"})
    definition = _spec()
    definition.update(version=2, inputs={}, outputs={})
    definition["nodes"][2]["config"].update(engine_def_id=preset["id"], input_from="chat1")
    del definition["edges"][1]["condition"]
    created = await workflows.create_workflow_def({"name": "null-result", "spec_json": definition})
    monkeypatch.setattr(Branch, "chat_and_record", AsyncMock(return_value=value))
    _FakeEngine.calls = []

    result = await run_workflow_def(
        created["id"], _session=Session(default_branch=_mock_chat_branch())
    )

    if expected is None:
        assert result["status"] == "failed"
        assert result["error"]["node_id"] == "eng1"
        assert "chat1" in result["error"]["error"] and "eng1" in result["error"]["error"]
        assert _FakeEngine.calls == []
    else:
        assert result["status"] == "completed"
        assert _FakeEngine.calls[0]["spec_input"] == expected
    from lionhub.serve.daemon.services.sessions import get_session

    stored = await get_session(result["run_id"])
    assert stored["status"] == result["status"]
    head = await workflows.get_workflow_def(created["id"])
    assert stored["workflow_revision_id"] == head["revision_id"]


async def test_pinned_run_reports_an_over_length_predecessor_result(patched_env, monkeypatch):
    from lionagi.session.branch import Branch
    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def
    from lionhub.serve.daemon.services.sessions import get_session

    workflows, engines = patched_env
    preset = await engines.create_engine_def({"name": "long-source", "kind": "research"})
    definition = _spec()
    definition.update(version=2, inputs={}, outputs={})
    definition["nodes"][2]["config"].update(engine_def_id=preset["id"], input_from="chat1")
    del definition["edges"][1]["condition"]
    created = await workflows.create_workflow_def({"name": "long-result", "spec_json": definition})
    monkeypatch.setattr(Branch, "chat_and_record", AsyncMock(return_value="z" * (256 * 1024 + 1)))
    _FakeEngine.calls = []

    result = await run_workflow_def(
        created["id"], _session=Session(default_branch=_mock_chat_branch())
    )

    assert result["status"] == "failed"
    assert result["error"]["node_id"] == "eng1"
    assert "chat1" in result["error"]["error"] and "eng1" in result["error"]["error"]
    assert "zzz" not in str(result["error"])
    assert _FakeEngine.calls == []
    assert (await get_session(result["run_id"]))["status"] == "failed"


@pytest.mark.parametrize(
    "operation_failed", [False, True], ids=["ordinary-error-field", "operation-failure"]
)
async def test_typed_object_output_distinguishes_a_failed_operation(
    patched_env, monkeypatch, operation_failed
):
    from lionagi.session.branch import Branch
    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    workflows, _ = patched_env
    spec = _spec()
    spec.update(version=2, inputs={}, outputs={"report": {"from_node": "chat1", "type": "object"}})
    spec["nodes"].pop()
    spec["edges"].pop()
    created = await workflows.create_workflow_def({"name": "typed-object", "spec_json": spec})

    value = {"error": "ordinary data", "kind": "report"}
    if operation_failed:
        chat = AsyncMock(side_effect=ValueError("operation failure"))
    else:
        chat = AsyncMock(return_value=value)
    monkeypatch.setattr(Branch, "chat_and_record", chat)
    session = Session(default_branch=_mock_chat_branch())

    result = await run_workflow_def(created["id"], _session=session)

    assert result == {
        "status": "failed" if operation_failed else "completed",
        "run_id": str(session.id),
        "outputs": {"report": None if operation_failed else value},
    }
    async with state_db_mod.StateDB() as db:
        stored = await db.get_session(str(session.id))
    assert stored["status"] == result["status"]


async def test_optional_and_required_outputs_on_a_skipped_branch(patched_env):
    from lionagi.session.session import Session
    from lionagi_studio.services.workflow_run import run_workflow_def

    workflows, engines = patched_env
    preset = await engines.create_engine_def({"name": "skip-me", "kind": "research"})
    definition = _spec()
    definition.update(
        version=2, inputs={}, outputs={"conditional": {"from_node": "eng1", "type": "object"}}
    )
    definition["nodes"][2]["config"].update(engine_def_id=preset["id"], input_from="chat1")
    definition["edges"][1]["condition"] = "False"
    created = await workflows.create_workflow_def(
        {"name": "optional-flow", "spec_json": definition}
    )

    async def run():
        return await run_workflow_def(
            created["id"], _session=Session(default_branch=_mock_chat_branch())
        )

    completed = await run()
    assert completed["status"] == "completed"
    assert completed["outputs"] == {"conditional": None}
    definition["outputs"]["conditional"]["required"] = True
    await workflows.update_workflow_def(created["id"], {"spec_json": definition})
    failed = await run()
    assert failed["status"] == "failed"
    assert failed["error"]["node_id"] == "eng1"
    assert "conditional" in failed["error"]["error"]
    assert "eng1" in failed["error"]["error"]


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ({"type": "string", "sensitive": True, "default": "private-example"}, "sensitive"),
        ({"type": "integer", "default": "private-example"}, "integer"),
        pytest.param({"type": "integer", "default": None}, "integer", id="null-default"),
        ({"type": "string", "max_length": 2, "default": "private-example"}, "max_length"),
        ({"type": "number", "minimum": 2, "default": 1}, "minimum"),
        ({"type": "array", "max_items": 1, "default": [1, 2]}, "max_items"),
        ({"type": "object", "max_depth": 1, "default": {"k": 1}}, "depth"),
    ],
)
async def test_definition_endpoints_validate_defaults_on_create_and_update(
    patched_env, field, reason
):
    from fastapi import HTTPException

    from lionagi_studio.services import workflow_defs

    definitions, _ = patched_env
    definition = _spec()
    definition.update(
        version=2,
        inputs={"token": field},
        outputs={},
    )
    definition["nodes"][2]["config"]["input"] = "example"
    body = workflow_defs.CreateWorkflowDefRequest(name="sensitive", spec_json=definition)
    with pytest.raises(HTTPException) as failure:
        await workflow_defs.create_workflow_def_route(body)
    assert failure.value.status_code == 422
    assert reason in failure.value.detail
    assert "token" in failure.value.detail
    assert "private-example" not in failure.value.detail
    assert await definitions.list_workflow_defs() == []

    created = await definitions.create_workflow_def({"name": "existing", "spec_json": _spec()})
    head = await definitions.get_workflow_def(created["id"])
    with pytest.raises(HTTPException) as failure:
        await workflow_defs.update_workflow_def_route(
            created["id"], workflow_defs.UpdateWorkflowDefRequest(spec_json=definition)
        )
    assert failure.value.status_code == 422
    assert reason in failure.value.detail
    assert "private-example" not in failure.value.detail
    assert await definitions.get_workflow_def(created["id"]) == head


async def test_library_shape_check_preserves_archived_workflow_reads(monkeypatch):
    from fastapi import HTTPException

    from lionagi_studio.services import workflow_defs

    archived = {"spec_json": {"version": 0}}
    fetch = AsyncMock(return_value=archived)
    monkeypatch.setattr(workflow_defs, "get_workflow_def", fetch)
    with pytest.raises(HTTPException) as error:
        await workflow_defs.get_workflow_def_route("saved", validate_shape=True)
    assert error.value.status_code == 422
    for selector in ({"revision": 1}, {"content_hash": "a" * 64}):
        assert (
            await workflow_defs.get_workflow_def_route("saved", validate_shape=True, **selector)
            == archived
        )


async def test_library_preflight_uses_canonical_graph_without_starting_a_run(
    patched_env, unstarted_workflow
):
    from fastapi import HTTPException

    svc, _ = patched_env
    spec = _spec()
    spec["nodes"].pop()
    spec["edges"].pop()
    workflow = await svc.create_workflow_def({"name": "preflight", "spec_json": spec})
    position = spec["nodes"][0]["pos"]
    position["x"] = 0.0  # The stored canonical JSON represents this as 0.
    body = svc.RunWorkflowDefRequest(expected_spec=spec)
    assert await svc.check_workflow_run_route(workflow["id"], body) == {"ready": True}

    position["x"] = False  # JSON false and numeric zero are distinct.
    with pytest.raises(HTTPException) as error:
        await svc.check_workflow_run_route(
            workflow["id"], svc.RunWorkflowDefRequest(expected_spec=spec)
        )
    assert error.value.status_code == 422
    assert error.value.detail == {
        "error": "The saved workflow has changed. Reopen it before running.",
        "node_id": None,
        "edge_id": None,
    }
    constructor, persist = unstarted_workflow
    constructor.assert_not_called()
    persist.assert_not_awaited()


async def test_library_check_and_launch_match_saved_graph(patched_env, tmp_path):
    """Use real HTTP handlers, real SQLite and the fixture's inert coding engine."""
    import httpx

    from lionagi_studio.app import app

    _, engines = patched_env
    preset = await engines.create_engine_def(
        {"name": "offline", "kind": "coding", "options": {"test_cmd": "pytest"}}
    )
    spec = _spec()
    spec["nodes"].pop(1)
    node = spec["nodes"][1]
    node["config"] = {"engine_def_id": preset["id"], "cwd": "."}
    spec["edges"] = [{"id": "e1", "from": "in", "to": node["id"]}]
    _FakeEngine.calls = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:

        async def save(name, content):
            r = await client.post("/api/workflow-defs/", json={"name": name, "spec_json": content})
            assert r.status_code == 201, r.text
            return "/api/workflow-defs/" + r.json()["id"]

        url = await save("offline-flow", spec)
        draft = await save("draft", {"version": 1, "nodes": [], "edges": []})
        assert {r["name"] for r in (await client.get("/api/workflow-defs/")).json()} == {
            "offline-flow",
            "draft",
        }
        for path, reason in [(url, "base_dir"), (draft, "executable")]:
            check = await client.post(path + "/check-run", json={})
            assert check.status_code == 422, check.text
            assert reason in check.json()["detail"]["error"]

        saved = (await client.get(url, params={"validate_shape": "true"})).json()
        request = {
            "inputs": {"topic": "ordinary"},
            "base_dir": str(tmp_path),
            "expected_spec": spec,
        }
        assert (await client.post(url + "/check-run", json=request)).json() == {"ready": True}
        assert _FakeEngine.calls == []
        launched = await client.post(url + "/run", json=request)
        assert launched.status_code == 202, launched.text
        assert launched.json()["status"] == "completed"
        assert len(_FakeEngine.calls) == 1
        session = await client.get("/api/sessions/" + launched.json()["run_id"])
        assert session.status_code == 200
        detail = session.json()
        assert detail["workflow_provenance"] == "pinned"
        assert detail["workflow_revision_id"] == saved["revision_id"]
        assert detail["workflow_revision"] == saved["revision"]
        assert detail["workflow_content_hash"] == saved["content_hash"]
        graph = detail["graph"]
        assert [n["id"] for n in graph["nodes"]] == ["in", "eng1"]
        assert [(e["id"], e["source"], e["target"]) for e in graph["edges"]] == [
            ("e1", "in", "eng1")
        ]

        node["config"]["engine_def_id"] = "missing-preset"
        assert (await client.put(url, json={"spec_json": spec})).status_code == 200
        request["expected_spec"] = None
        invalid = await client.post(url + "/check-run", json=request)
        assert invalid.status_code == 422
        assert "unknown engine_def_id" in invalid.json()["detail"]["error"]
        request["expected_spec"] = {"version": 1}
        changed = await client.post(url + "/run", json=request)
        assert changed.status_code == 422
        assert "changed" in changed.json()["detail"]["error"]
        assert len(_FakeEngine.calls) == 1


async def test_library_check_and_launch_typed_workflow(patched_env, monkeypatch):
    from unittest.mock import Mock

    import httpx

    import lionagi.session.session as session_mod
    from lionagi_studio.app import app
    from lionagi_studio.services import workflow_run

    workflows, engines = patched_env
    preset = await engines.create_engine_def({"name": "bound-engine", "kind": "research"})
    spec = _spec()
    spec["version"] = 2
    spec["inputs"] = {"topic": {"type": "string", "required": True}}
    spec["outputs"] = {"selected": {"from_node": "chat1", "type": "string", "required": True}}
    spec["nodes"][1]["config"]["prompt"] = "Review {topic}."
    spec["nodes"][2]["config"].update(engine_def_id=preset["id"], input_from="chat1")
    saved = await workflows.create_workflow_def({"name": "typed-library", "spec_json": spec})
    url = f"/api/workflow-defs/{saved['id']}"

    init = session_mod.Session.__init__
    constructor = Mock()

    def init_with_mock_chat(session, **kwargs):
        constructor()
        kwargs.setdefault("default_branch", _mock_chat_branch())
        init(session, **kwargs)

    persist = AsyncMock(wraps=workflow_run._setup_run_persist)
    monkeypatch.setattr(session_mod.Session, "__init__", init_with_mock_chat)
    monkeypatch.setattr(workflow_run, "_setup_run_persist", persist)
    _FakeEngine.calls = []
    request = {"inputs": {"topic": "typed input"}, "expected_spec": spec}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        missing = await client.post(url + "/check-run", json={"expected_spec": spec})
        assert missing.status_code == 422, missing.text
        assert missing.json()["detail"] == {
            "error": "missing workflow input topic",
            "node_id": "chat1",
            "edge_id": None,
        }
        revision_response = await client.get(url, params={"validate_shape": "true"})
        assert revision_response.status_code == 200, revision_response.text
        revision = revision_response.json()

        ready = await client.post(url + "/check-run", json=request)
        assert ready.status_code == 200, ready.text
        assert ready.json() == {"ready": True}
        constructor.assert_not_called()
        persist.assert_not_awaited()
        assert _FakeEngine.calls == []
        async with state_db_mod.StateDB() as db:
            assert await db.list_sessions() == []

        launched = await client.post(url + "/run", json=request)
        assert launched.status_code == 202, launched.text
        result = launched.json()
        assert result["status"] == "completed"
        assert result["outputs"] == {"selected": "go"}
        constructor.assert_called_once_with()
        persist.assert_awaited_once()
        assert [call["spec_input"] for call in _FakeEngine.calls] == ["go"]
        session = await client.get("/api/sessions/" + result["run_id"])
        assert session.status_code == 200, session.text
        detail = session.json()
        assert detail["workflow_revision_id"] == revision["revision_id"]
        assert detail["workflow_content_hash"] == revision["content_hash"]
        assert [node["id"] for node in detail["graph"]["nodes"]] == ["in", "chat1", "eng1"]


async def test_library_check_leaves_a_missing_default_store_absent(
    patched_env, monkeypatch, tmp_path, unstarted_workflow
):
    from fastapi import HTTPException

    svc, _ = patched_env
    monkeypatch.setattr(
        state_db_mod,
        "settings",
        state_db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": None}),
    )
    path = tmp_path / "state.db"
    assert not path.exists()
    with pytest.raises(HTTPException) as error:
        await svc.check_workflow_run_route("unavailable", svc.RunWorkflowDefRequest())
    assert error.value.status_code == 404
    assert not path.exists()
    constructor, persist = unstarted_workflow
    constructor.assert_not_called()
    persist.assert_not_awaited()


def _profile_node(node_id, kind="agent", *, prompt="Read {topic}"):
    return {
        "id": node_id,
        "kind": kind,
        "pos": {"x": 0, "y": 0},
        "config": {"role": "fixed-reviewer", "prompt": prompt},
    }


def _profile_definition():
    return {
        "version": 2,
        "inputs": {"topic": {"type": "string", "required": True}},
        "outputs": {"judgement": {"type": "object", "from_node": "gate", "required": True}},
        "nodes": [
            _profile_node("start"),
            _profile_node("gate", "gate"),
            _profile_node("join"),
            _profile_node("end"),
        ],
        "edges": [
            {"id": "start-join", "from": "start", "to": "join"},
            {"id": "gate-join", "from": "gate", "to": "join"},
            {"id": "join-end", "from": "join", "to": "end"},
        ],
    }


@pytest.fixture
def fixed_profile(tmp_path, monkeypatch):
    from lionhub.orchestration import runs, spawn

    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".lionagi"
    monkeypatch.setattr(spawn, "is_user_lionagi_dir", lambda candidate: candidate == directory)
    agents = directory / "agents"
    agents.mkdir(parents=True)
    profile = agents / "fixed-reviewer.md"
    profile.write_text("---\nmodel: openai/gpt-4.1-mini\neffort: low\n---\nReview carefully.")
    monkeypatch.setattr(spawn, "_find_lionagi_dirs", lambda *_: [directory])
    monkeypatch.setattr(spawn, "_plugin_agent_profiles", lambda: {})
    monkeypatch.setattr(runs, "RUNS_ROOT", tmp_path / "runs")
    return profile


@pytest.mark.parametrize(
    ("wire", "verdict", "problem", "veto", "required"),
    [
        ('{"verdict":"reject","findings":"change it"}', "reject", None, True, False),
        (
            '{"verdict":"approve_with_fixes","findings":"minor"}',
            "approve_with_fixes",
            None,
            False,
            False,
        ),
        ('{"verdict":"approve","findings":"ready"}', "approve", None, False, False),
        ('{"findings":"absent"}', "reject", "Missing", True, False),
        ('{"verdict":"maybe","findings":"unsure"}', "reject", "Invalid", True, False),
        pytest.param(
            '{"verdict":"reject","findings":"blocked"}',
            "reject",
            None,
            True,
            True,
            id="required-skipped-output",
        ),
    ],
)
async def test_pinned_profile_turns_and_transitive_gate(
    patched_env, fixed_profile, monkeypatch, wire, verdict, problem, veto, required
):
    from lionagi.session.session import Session
    from lionagi.testing import LionAGIMockFactory
    from lionagi_studio.services.workflow_run import run_workflow_def
    from lionhub.serve.cli.orchestrate import _orchestration as workers
    from lionhub.serve.cli.orchestrate import flow as planned
    from lionhub.state.db import StateDB

    svc, _ = patched_env
    spec = _profile_definition()
    spec["outputs"]["downstream"] = {
        "from_node": "end",
        "type": "object" if veto else "string",
        "required": required,
    }
    created = await svc.create_workflow_def({"name": "authored profile turns", "spec_json": spec})
    saved = await svc.get_workflow_def_route(created["id"])
    assert saved["spec_json"] == spec
    planner = AsyncMock(side_effect=AssertionError("a fixed workflow called the planner"))
    monkeypatch.setattr(planned, "plan", planner)
    replies = iter(('{"gate_verdict":"reject"}', wire, "joined", "end"))
    models = []

    def inert_model(model_spec, **settings):
        assert model_spec == "openai/gpt-4.1-mini"
        assert settings["effort_override"] == "low"
        assert settings["bypass"] is False and settings["yolo"] is False
        model = LionAGIMockFactory.create_mocked_imodel(response=next(replies))
        models.append(model)
        return model

    monkeypatch.setattr(workers, "build_imodel_from_spec", inert_model)
    original = Session.flow
    observed = {}

    async def capture(session, graph, **kwargs):
        assert not kwargs.get("reactive") and not kwargs.get("spawn_type")
        observed["graph"] = graph
        observed["result"] = await original(session, graph, **kwargs)
        return observed["result"]

    monkeypatch.setattr(Session, "flow", capture)
    session = Session(default_branch=_mock_chat_branch())
    result = await run_workflow_def(created["id"], {"topic": "bound value"}, _session=session)
    graph = observed["graph"]
    nodes = {op.metadata["reference_id"]: op for op in graph.internal_nodes}
    judgement = observed["result"]["operation_results"][nodes["gate"].id]
    if required:
        assert result["status"] == "failed"
        assert result["error"]["node_id"] == "end"
        assert "missing required output downstream" in result["error"]["error"]
    else:
        assert result["status"] == "completed"
        assert result["outputs"] == {"judgement": judgement, "downstream": None if veto else "end"}
    assert judgement["verdict"] == verdict
    assert (judgement.get("gate_verdict") == "reject") is veto
    if not veto:
        assert "gate_verdict" not in judgement
    if problem:
        assert problem in judgement["findings"]
    planner.assert_not_awaited()

    assert set(nodes) == {"start", "gate", "join", "end"}
    names = {op.id: key for key, op in nodes.items()}
    assert {(names[e.head], names[e.tail]) for e in graph.internal_edges} == {
        (e["from"], e["to"]) for e in spec["edges"]
    }
    assert len({op.branch_id for op in nodes.values()}) == 4
    assert all(session.branches[op.branch_id].name == key for key, op in nodes.items())
    assert all(op.parameters["instruction"] == "Read bound value" for op in nodes.values())
    assert [m.invoke.await_count for m in models] == [1, 1, int(not veto), int(not veto)]
    if veto:
        for key in ("join", "end"):
            assert (
                observed["result"]["operation_results"][nodes[key].id]["reason_code"]
                == "upstream_gate_reject"
            )
    else:
        assert (
            nodes["join"].parameters["context"][f"{nodes['start'].id}_result"]
            == '{"gate_verdict":"reject"}'
        )
    async with StateDB() as db:
        row = await db.get_session(result["run_id"])
    early = row["node_metadata"]["early_graph"]
    assert row["node_metadata"]["workflow_content_hash"] == saved["content_hash"]
    assert [edge["id"] for edge in early["edges"]] == [edge["id"] for edge in spec["edges"]]
    assert all(
        n["assignment"] == "fixed-reviewer" and n["prompt"] == "Read {topic}"
        for n in early["nodes"]
    )


@pytest.mark.parametrize("kind", ["agent", "gate"])
@pytest.mark.parametrize(
    "field", ["no-role", "no-prompt", "blank", "model", "effort", "modes", "spawn"]
)
def test_saved_profile_nodes_have_closed_version_two_config(kind, field):
    from lionagi_studio.services.workflow_defs import _validate_spec

    node = _profile_node("leg", kind)
    config = node["config"]
    if field.startswith("no-"):
        del config[field.removeprefix("no-")]
    elif field == "blank":
        config["role"] = "  "
    else:
        config[field] = "explicit"
    with pytest.raises(ValueError, match="leg"):
        _validate_spec({"version": 2, "nodes": [node]})
    with pytest.raises(ValueError, match="invalid kind"):
        _validate_spec({"version": 1, "nodes": [_profile_node("leg", kind)]})


@pytest.mark.parametrize("mode", ["missing", "unreadable", "cycle"])
async def test_profile_refusal_precedes_session(patched_env, fixed_profile, monkeypatch, mode):
    from lionagi_studio.services import workflow_run
    from lionagi_studio.services.workflow_compile import WorkflowCompileError

    svc, _ = patched_env
    spec = _profile_definition()
    if mode == "cycle":
        spec["edges"].append({"id": "cycle", "from": "end", "to": "gate"})
    elif mode == "missing":
        fixed_profile.unlink()
    else:
        fixed_profile.write_bytes(b"\xff")
    created = await svc.create_workflow_def({"name": "refused profile", "spec_json": spec})
    persist = AsyncMock(side_effect=AssertionError("refusal persisted a session"))
    monkeypatch.setattr(workflow_run, "_setup_run_persist", persist)
    with pytest.raises(WorkflowCompileError) as problem:
        await workflow_run.run_workflow_def(created["id"], {"topic": "unused"})
    if mode == "cycle":
        assert "cycle" in str(problem.value)
    else:
        assert problem.value.node_id == "start"
        assert ("could not be found" if mode == "missing" else "could not be read") in str(
            problem.value
        )
    persist.assert_not_awaited()


@pytest.mark.parametrize(
    ("pin_profiles", "with_tools"),
    [
        pytest.param(True, False, id="checked-profiles"),
        pytest.param(False, False, id="fresh-profiles"),
        pytest.param(True, True, id="checked-profiles-with-tools"),
    ],
)
async def test_library_check_and_launch_profile_workflow(
    patched_env, fixed_profile, monkeypatch, pin_profiles, with_tools
):
    from unittest.mock import Mock

    import httpx

    from lionagi.session.session import Session
    from lionagi.testing import LionAGIMockFactory
    from lionagi_studio.app import app
    from lionagi_studio.services import workflow_run
    from lionhub.orchestration import runs, spawn
    from lionhub.serve.cli.orchestrate import _orchestration as workers

    svc, _ = patched_env
    spec = _profile_definition()
    spec["outputs"]["final"] = {"type": "string", "from_node": "end", "required": True}
    saved = await svc.create_workflow_def({"name": "checked profile", "spec_json": spec})
    url = f"/api/workflow-defs/{saved['id']}"
    request = {"inputs": {"topic": "bound value"}, "expected_spec": spec}

    profile_model = "claude_code/claude-sonnet-4-6" if with_tools else "openai/gpt-4.1-mini"
    tool_settings = {"tools": ["Read"]} if with_tools else {}
    profile_bytes = fixed_profile.read_bytes()
    if with_tools:
        profile_bytes = (
            f"---\nmodel: {profile_model}\neffort: low\ntools: [Read]\n---\nReview carefully."
        ).encode()
    raw_profile = profile_bytes.replace(b"\n", b"\r\n")
    fixed_profile.write_bytes(raw_profile)
    lookup = Mock(wraps=spawn._load_agent_profile_with_source)
    worker = AsyncMock(wraps=workers.build_worker_branch)
    persist = AsyncMock(wraps=workflow_run._setup_run_persist)
    monkeypatch.setattr(spawn, "_load_agent_profile_with_source", lookup)
    monkeypatch.setattr(workers, "build_worker_branch", worker)
    monkeypatch.setattr(workflow_run, "_setup_run_persist", persist)

    replies = iter(("first", '{"verdict":"approve","findings":"ready"}', "joined", "finished"))
    models = []

    def inert_model(model_spec, **settings):
        assert model_spec == profile_model
        parsed, effort = settings["_prepared_spec"]
        assert parsed.model == profile_model
        assert effort == "low"
        assert settings["tool_settings"] == tool_settings
        model = LionAGIMockFactory.create_mocked_imodel(response=next(replies))
        models.append(model)
        return model

    model_builder = Mock(side_effect=inert_model)
    monkeypatch.setattr(workers, "build_imodel_from_spec", model_builder)
    original_init, original_flow = Session.__init__, Session.flow
    constructor = Mock()
    observed = {}

    def init(session, **kwargs):
        constructor()
        kwargs.setdefault("default_branch", _mock_chat_branch())
        original_init(session, **kwargs)

    async def capture(session, graph, **kwargs):
        observed.update(session=session, graph=graph)
        return await original_flow(session, graph, **kwargs)

    monkeypatch.setattr(Session, "__init__", init)
    monkeypatch.setattr(Session, "flow", capture)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        revision_response = await client.get(url, params={"validate_shape": "true"})
        assert revision_response.status_code == 200, revision_response.text
        revision = revision_response.json()
        missing = await client.post(url + "/check-run", json={"expected_spec": spec})
        assert missing.status_code == 422, missing.text
        assert missing.json()["detail"] == {
            "error": "missing workflow input topic",
            "node_id": "start",
            "edge_id": None,
        }
        lookup.assert_not_called()

        ready = await client.post(url + "/check-run", json=request)
        assert ready.status_code == 200, ready.text
        expected_identity = {
            "source_path": str(fixed_profile),
            "content_hash": sha256(raw_profile).hexdigest(),
            "model": profile_model,
            "effort": "low",
            "tool_settings": tool_settings,
        }
        profiles = {node["id"]: expected_identity for node in spec["nodes"]}
        assert ready.json() == {"ready": True, "profiles": profiles}
        lookup.assert_called_once()
        assert lookup.call_args.args[0] == "fixed-reviewer"
        constructor.assert_not_called()
        worker.assert_not_awaited()
        model_builder.assert_not_called()
        persist.assert_not_awaited()
        assert not runs.RUNS_ROOT.exists()
        async with state_db_mod.StateDB() as db:
            assert await db.list_sessions() == []

        if pin_profiles:
            request["expected_profiles"] = ready.json()["profiles"]
        else:
            fixed_profile.write_bytes(raw_profile + b"\r\nAdd one more review note.")
            expected_identity["content_hash"] = sha256(fixed_profile.read_bytes()).hexdigest()
        launched = await client.post(url + "/run", json=request)
        assert launched.status_code == 202, launched.text
        result = launched.json()
        assert result["status"] == "completed"
        assert result["outputs"] == {
            "judgement": {"verdict": "approve", "findings": "ready"},
            "final": "finished",
        }
        assert [args.args[0] for args in lookup.call_args_list] == ["fixed-reviewer"] * 2
        constructor.assert_called_once()
        persist.assert_awaited_once()
        assert worker.await_count == model_builder.call_count == len(spec["nodes"])
        assert [model.invoke.await_count for model in models] == [1] * len(spec["nodes"])

        session = observed["session"]
        nodes = {op.metadata["reference_id"]: op for op in observed["graph"].internal_nodes}
        assert set(nodes) == {node["id"] for node in spec["nodes"]}
        assert len({op.branch_id for op in nodes.values()}) == len(nodes)
        assert all(session.branches[op.branch_id].name == key for key, op in nodes.items())

        session_response = await client.get("/api/sessions/" + result["run_id"])
        assert session_response.status_code == 200, session_response.text
        detail = session_response.json()
        assert detail["workflow_revision_id"] == revision["revision_id"]
        assert detail["workflow_content_hash"] == revision["content_hash"]
        assert detail["workflow_profiles"] == profiles
        assert [(e["id"], e["source"], e["target"]) for e in detail["graph"]["edges"]] == [
            (e["id"], e["from"], e["to"]) for e in spec["edges"]
        ]


@pytest.mark.parametrize(
    ("profile_text", "reason"),
    [
        pytest.param(None, "could not be found", id="missing-profile"),
        pytest.param(b"\xff", "could not be read", id="unreadable-profile"),
        pytest.param(
            b"---\nmodel: null\n---\nReview.",
            "profile 'fixed-reviewer' declares no model",
            id="absent-model",
        ),
        pytest.param(
            b"---\nmodel: '  '\n---\nReview.",
            "profile 'fixed-reviewer' declares no model",
            id="blank-model",
        ),
        pytest.param(
            b"---\nmodel: [openai/gpt-4.1-mini]\n---\nReview.",
            "model must be a non-empty string",
            id="sequence-model",
        ),
        pytest.param(
            b"---\nmodel: {name: openai/gpt-4.1-mini}\n---\nReview.",
            "model must be a non-empty string",
            id="mapping-model",
        ),
        pytest.param(
            b"---\nmodel: claude_code/claude-sonnet-4-6\nscratch: keep\n---\nReview.",
            "declares scratch",
            id="scratch-worker",
        ),
        pytest.param(
            b"---\nmodel: claude_code/claude-sonnet-4-6\n"
            b"completion_marker: {file: report.md, text: 'STATUS: PENDING'}\n---\nReview.",
            "profile 'fixed-reviewer' sets completion_marker, which a saved workflow does not "
            "check",
            id="completion-marker-worker",
        ),
        pytest.param(
            b"---\nmodel: claude_code/claude-sonnet-4-6\ncompletion_status: true\n---\nReview.",
            "profile 'fixed-reviewer' sets completion_status, which a saved workflow does not "
            "check",
            id="completion-status-worker",
        ),
        pytest.param(
            b"---\nmodel: gemini-api/gemini-3.1-pro-high\n---\nReview.",
            "does not support effort",
            id="unsupported-effort",
        ),
        pytest.param(
            b"---\nmodel: claude_code/claude-sonnet-4-6\ntools: []\n---\nReview.",
            "sets tools to an empty list",
            id="malformed-profile-tools",
        ),
    ],
)
async def test_library_and_launch_refuse_the_same_profile_before_binding(
    patched_env, fixed_profile, monkeypatch, unstarted_workflow, profile_text, reason
):
    from unittest.mock import Mock

    import httpx

    from lionagi_studio.app import app
    from lionhub.orchestration import runs
    from lionhub.serve.cli.orchestrate import _orchestration as workers

    if profile_text is None:
        fixed_profile.unlink()
    else:
        fixed_profile.write_bytes(profile_text)
    worker = AsyncMock(side_effect=AssertionError("a refused profile reached worker binding"))
    model_builder = Mock(side_effect=AssertionError("a refused profile reached model construction"))
    monkeypatch.setattr(workers, "build_worker_branch", worker)
    monkeypatch.setattr(workers, "build_imodel_from_spec", model_builder)

    svc, _ = patched_env
    spec = _profile_definition()
    saved = await svc.create_workflow_def({"name": "refused profile", "spec_json": spec})
    url = f"/api/workflow-defs/{saved['id']}"
    request = {"inputs": {"topic": "bound value"}, "expected_spec": spec}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        checked = await client.post(url + "/check-run", json=request)
        launched = await client.post(url + "/run", json=request)
        assert checked.status_code == 422, checked.text
        assert launched.status_code == 422, launched.text
        detail = checked.json()["detail"]
        assert detail == launched.json()["detail"]
        assert detail["node_id"] == "start" and detail["edge_id"] is None
        assert reason in detail["error"]

    constructor, persist = unstarted_workflow
    constructor.assert_not_called()
    persist.assert_not_awaited()
    worker.assert_not_awaited()
    model_builder.assert_not_called()
    assert not runs.RUNS_ROOT.exists()
    async with state_db_mod.StateDB() as db:
        assert await db.list_sessions() == []


@pytest.mark.parametrize(
    ("change", "reason", "node_id"),
    [
        ("revision", "The saved workflow has changed", None),
        ("profile", "could not be found", "start"),
    ],
)
async def test_library_profile_launch_rechecks_revision_and_role(
    patched_env, fixed_profile, unstarted_workflow, change, reason, node_id
):
    from copy import deepcopy

    import httpx

    from lionagi_studio.app import app
    from lionhub.orchestration import runs

    svc, _ = patched_env
    spec = _profile_definition()
    saved = await svc.create_workflow_def({"name": "fresh profile check", "spec_json": spec})
    url = f"/api/workflow-defs/{saved['id']}"
    request = {"inputs": {"topic": "bound value"}, "expected_spec": spec}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        checked = await client.post(url + "/check-run", json=request)
        assert checked.status_code == 200, checked.text
        assert checked.json()["ready"] is True
        assert set(checked.json()["profiles"]) == {node["id"] for node in spec["nodes"]}
        if change == "revision":
            newer = deepcopy(spec)
            newer["nodes"][0]["config"]["prompt"] = "Reconsider {topic}"
            await svc.update_workflow_def(saved["id"], {"spec_json": newer})
        else:
            fixed_profile.unlink()

        launched = await client.post(url + "/run", json=request)
        assert launched.status_code == 422, launched.text
        detail = launched.json()["detail"]
        assert detail["node_id"] == node_id and detail["edge_id"] is None
        assert reason in detail["error"]

    constructor, persist = unstarted_workflow
    constructor.assert_not_called()
    persist.assert_not_awaited()
    assert not runs.RUNS_ROOT.exists()
    async with state_db_mod.StateDB() as db:
        assert await db.list_sessions() == []


@pytest.mark.parametrize("change", ["edited-profile", "extra-null-node"])
async def test_changed_profile_pin_refuses_before_session(
    patched_env, fixed_profile, unstarted_workflow, change
):
    import httpx

    from lionagi_studio.app import app

    raw = b"---\nmodel: claude_code/claude-sonnet-4-6\neffort: low\ntools: [Read]\n---\nReview."
    fixed_profile.write_bytes(raw)
    svc, _ = patched_env
    spec = _profile_definition()
    saved = await svc.create_workflow_def({"name": "checked agent roles", "spec_json": spec})
    original = await svc.get_workflow_def(saved["id"])
    url = f"/api/workflow-defs/{saved['id']}"
    body = {"inputs": {"topic": "bound value"}, "expected_spec": spec}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        checked = await client.post(url + "/check-run", json=body)
        assert checked.status_code == 200, checked.text
        profiles = checked.json()["profiles"]
        assert set(profiles) == {node["id"] for node in spec["nodes"]}
        assert profiles["gate"]["tool_settings"] == {"tools": ["Read"]}
        assert profiles["gate"]["content_hash"] == sha256(raw).hexdigest()
        if change == "edited-profile":
            fixed_profile.write_bytes(raw + b"\nA new instruction.")
            fresh = await client.post(url + "/check-run", json=body)
            assert fresh.status_code == 200, fresh.text
            digest = fresh.json()["profiles"]["gate"]["content_hash"]
            assert digest == sha256(fixed_profile.read_bytes()).hexdigest()
            assert digest != profiles["gate"]["content_hash"]
            assert await svc.get_workflow_def(saved["id"]) == original
            mismatched_node = min(profiles)
        else:
            mismatched_node = "unexpected-node"
            profiles[mismatched_node] = None

        launched = await client.post(url + "/run", json={**body, "expected_profiles": profiles})
        assert launched.status_code == 422, launched.text
        assert launched.json()["detail"] == {
            "error": "The saved workflow profile has changed. Check it again before running.",
            "node_id": mismatched_node,
            "edge_id": None,
        }

    constructor, persist = unstarted_workflow
    constructor.assert_not_called()
    persist.assert_not_awaited()
    async with state_db_mod.StateDB() as db:
        assert await db.list_sessions() == []
        assert await db.list_invocations() == []


@pytest.mark.parametrize("version", [1, "1", None, 3], ids=["v1", "text", "missing", "other"])
@pytest.mark.parametrize("operation", ["check-run", "run"])
async def test_legacy_sensitive_input_refuses_before_session(
    patched_env, unstarted_workflow, operation, version
):
    import httpx

    from lionagi_studio.app import app

    definition_id = "historical-sensitive-map"
    spec = _spec()
    if version is None:
        del spec["version"]
    else:
        spec["version"] = version
    spec["inputs"] = {"token": {"sensitive": True}}
    async with state_db_mod.StateDB() as db:
        await db.create_workflow_def(
            {"id": definition_id, "name": "historical sensitive map", "spec_json": spec}
        )

    url = f"/api/workflow-defs/{definition_id}"
    marker = "synthetic-workflow-input-value"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        refused = await client.post(f"{url}/{operation}", json={"inputs": {"token": marker}})
        assert refused.status_code == 422, refused.text
        assert refused.json() == {
            "detail": {
                "error": "sensitive input 'token' requires a reference resolver",
                "node_id": None,
                "edge_id": None,
            }
        }
        assert marker not in refused.text

        historical = await client.get(url, params={"revision": 1, "validate_shape": "true"})
        assert historical.status_code == 200, historical.text
        assert historical.json()["spec_json"] == spec

    constructor, persist = unstarted_workflow
    constructor.assert_not_called()
    persist.assert_not_awaited()
    async with state_db_mod.StateDB() as db:
        assert await db.list_sessions() == []
        assert await db.list_invocations() == []


async def test_valid_legacy_workflow_passes_its_inputs_to_the_run(patched_env, monkeypatch):
    import httpx

    from lionagi.session.session import Session
    from lionagi_studio.app import app

    _, engines = patched_env
    preset = await engines.create_engine_def({"name": "legacy-engine", "kind": "research"})
    spec = _spec()
    spec["nodes"].pop(1)
    node = spec["nodes"][1]
    node["config"] = {"engine_def_id": preset["id"]}
    spec["edges"] = [{"id": "e1", "from": "in", "to": node["id"]}]
    contexts = []
    original_flow = Session.flow

    async def record_context(session, graph, **kwargs):
        contexts.append(dict(kwargs["context"]))
        return await original_flow(session, graph, **kwargs)

    monkeypatch.setattr(Session, "flow", record_context)
    _FakeEngine.calls = []
    body = {"inputs": {"topic": "ordinary legacy context"}}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as client:
        created = await client.post(
            "/api/workflow-defs/", json={"name": "valid legacy workflow", "spec_json": spec}
        )
        assert created.status_code == 201, created.text
        url = "/api/workflow-defs/" + created.json()["id"]

        checked = await client.post(url + "/check-run", json=body)
        assert checked.status_code == 200, checked.text
        assert checked.json() == {"ready": True}
        assert contexts == []
        assert _FakeEngine.calls == []

        started = await client.post(url + "/run", json=body)
        assert started.status_code == 202, started.text
        assert started.json()["status"] == "completed"
    assert contexts == [body["inputs"]]
    assert len(_FakeEngine.calls) == 1
