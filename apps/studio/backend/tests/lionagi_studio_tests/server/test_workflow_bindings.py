# Copyright (c) 2026, HaiyangLi
# SPDX-License-Identifier: Apache-2.0
"""Public fixed-workflow admission and output contracts."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from lionagi_studio.services import workflow_defs, workflow_run
from lionagi_studio.services.workflow_compile import WorkflowCompileError


def spec():
    return {
        "version": 2,
        "nodes": [
            {
                "id": "review",
                "kind": "chat",
                "pos": {"x": 0, "y": 0},
                "config": {"prompt": "Review {topic}"},
            }
        ],
        "edges": [],
        "inputs": {"topic": {"type": "string", "required": True, "max_length": 20}},
        "outputs": {"report": {"from_node": "review", "type": "string", "required": True}},
    }


def test_typed_definition_is_accepted_at_save():
    workflow_defs._validate_spec(spec())


async def test_missing_field_is_refused_before_session_creation(monkeypatch):
    monkeypatch.setattr(
        workflow_defs, "get_workflow_def", AsyncMock(return_value={"spec_json": spec()})
    )
    setup = AsyncMock(side_effect=AssertionError("session persistence reached before binding"))
    monkeypatch.setattr(workflow_run, "_setup_run_persist", setup)
    with pytest.raises(WorkflowCompileError, match="topic") as error:
        await workflow_run.run_workflow_def("example", {})
    assert error.value.node_id == "review"
    setup.assert_not_awaited()


@pytest.mark.parametrize(
    ("changes", "value", "message"),
    [
        ({"type": "integer"}, True, "integer"),
        ({"type": "number"}, float("inf"), "finite"),
        ({"type": "integer", "minimum": 2}, 1, "minimum"),
        ({"type": "number", "maximum": 1}, 1.5, "maximum"),
        ({"type": "array", "max_items": 1}, [1, 2], "max_items"),
        ({"type": "object", "max_items": 1}, {"a": 1, "b": 2}, "max_items"),
        ({"type": "object", "max_depth": 2}, {"a": {"b": 1}}, "depth"),
        ({"type": "string", "max_length": 3}, "do-not-disclose", "max_length"),
        ({"type": "string", "sensitive": True}, "do-not-disclose", "sensitive"),
    ],
)
async def test_invalid_field_reports_node_before_admission(monkeypatch, changes, value, message):
    definition = spec()
    definition["inputs"]["topic"] = changes
    monkeypatch.setattr(
        workflow_defs, "get_workflow_def", AsyncMock(return_value={"spec_json": definition})
    )
    setup = AsyncMock(side_effect=AssertionError("binding errors cannot create a session"))
    monkeypatch.setattr(workflow_run, "_setup_run_persist", setup)
    with pytest.raises(WorkflowCompileError, match=message) as error:
        await workflow_run.run_workflow_def("example", {"topic": value})
    assert error.value.node_id == "review"
    assert "topic" in error.value.message
    assert "do-not-disclose" not in error.value.message
    setup.assert_not_awaited()


def test_binding_is_literal_canonical_and_preserves_falsy_inputs():
    from lionagi_studio.services._workflow_bindings import _bind_inputs

    definition = spec()
    definition["inputs"] = {
        "n": {"type": "integer"},
        "yes": {"type": "boolean"},
        "empty": {"type": "string"},
        "obj": {"type": "object"},
        "arr": {"type": "array"},
        "fallback": {"type": "string", "default": "{n}"},
    }
    template = "{n}:{yes}:{empty}:{obj}:{arr}:{fallback}:{n.x}:{obj[0]}:{}"
    definition["nodes"][0]["config"]["prompt"] = template
    bound = _bind_inputs(
        definition, {"n": 0, "yes": False, "empty": "", "obj": {"z": 1, "a": 2}, "arr": [False, 0]}
    )
    assert (
        bound["nodes"][0]["config"]["prompt"]
        == '0:false::{"a":2,"z":1}:[false,0]:{n}:{n.x}:{obj[0]}:{}'
    )
    assert definition["nodes"][0]["config"]["prompt"] == template


def test_closed_declarations_and_safe_defaults():
    definition = spec()
    definition["inputs"]["topic"]["sensitive"] = True
    definition["inputs"]["topic"]["default"] = "do-not-disclose"
    with pytest.raises(ValueError, match="sensitive") as failure:
        workflow_defs._validate_spec(definition)
    assert "do-not-disclose" not in str(failure.value)
    definition["inputs"]["topic"] = {"type": "string", "unrecognized": "do-not-disclose"}
    with pytest.raises(ValueError, match="unrecognized") as failure:
        workflow_defs._validate_spec(definition)
    assert "do-not-disclose" not in str(failure.value)


def test_missing_placeholders_unknown_inputs_and_expanded_limit():
    from lionagi_studio.services._workflow_bindings import _bind_inputs
    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    definition = spec()
    with pytest.raises(WorkflowCompileError, match="undeclared workflow input"):
        _bind_inputs(definition, {"extra": "anything"})
    definition["nodes"][0]["config"]["prompt"] = "{missing}"
    with pytest.raises(WorkflowCompileError, match="missing") as failure:
        _bind_inputs(definition, {"topic": "hi"})
    assert failure.value.node_id == "review"
    definition["nodes"][0]["config"]["prompt"] = "{topic}{topic}"
    definition["inputs"]["topic"] = {"type": "string"}
    with pytest.raises(WorkflowCompileError, match="assembled prompt") as failure:
        _bind_inputs(definition, {"topic": "x" * (MAX_SPEC_PROMPT_CHARS // 2 + 1)})
    assert failure.value.node_id == "review"


def test_output_selection_uses_authored_id_and_preserves_missing_optional():
    from lionagi_studio.services._workflow_bindings import _select_outputs

    definition = spec()
    definition["nodes"].append({**definition["nodes"][0], "id": "other"})
    definition["outputs"]["extra"] = {"from_node": "other", "type": "boolean"}
    workflow_defs._validate_spec(definition)
    outputs = definition["outputs"]
    ids = {"review": "review-op", "other": "other-op"}
    assert _select_outputs(outputs, ids, {"ignored": 42, "review-op": ""}) == {
        "report": "",
        "extra": None,
    }
    assert _select_outputs(outputs, ids, {"review-op": "ok", "other-op": False}) == {
        "report": "ok",
        "extra": False,
    }
    for results in ({}, {"review-op": False}):
        with pytest.raises(WorkflowCompileError, match="report") as failure:
            _select_outputs(outputs, ids, results)
        assert failure.value.node_id == "review"


@pytest.mark.parametrize(
    ("binding", "error"),
    [
        ({}, "exactly one"),
        ({"input": "{topic}", "input_from": "review"}, "exactly one"),
        ({"input_from": "absent"}, "direct predecessor"),
        ({"input_from": "marker"}, "executable predecessor"),
    ],
)
async def test_engine_binding_requires_one_declared_source(binding, error):
    from lionagi_studio.services.workflow_compile import compile_workflow_def

    definition = spec()
    definition["nodes"].extend(
        [
            {"id": "marker", "kind": "input", "pos": {"x": 0, "y": 0}},
            {
                "id": "engine",
                "kind": "engine",
                "config": {"engine_def_id": "research", **binding},
                "pos": {"x": 0, "y": 0},
            },
        ]
    )
    definition["edges"] = [{"id": "e", "from": "marker", "to": "engine"}]
    with pytest.raises(WorkflowCompileError, match=error) as refusal:
        await compile_workflow_def(
            definition,
            inputs={"topic": "part"},
            resolve_engine_def=AsyncMock(return_value={"kind": "research"}),
        )
    assert refusal.value.node_id == "engine"


async def test_compiler_receives_templates_with_canonical_data_and_early_graph_retains_template():
    from lionagi_studio.services.workflow_compile import build_early_graph, compile_workflow_def

    definition = spec()
    definition["nodes"].append(
        {
            "id": "engine",
            "kind": "engine",
            "config": {"engine_def_id": "research", "input": "Go {topic}"},
            "pos": {"x": 1, "y": 0},
        }
    )
    graph, ids = await compile_workflow_def(
        definition,
        inputs={"topic": "actual"},
        resolve_engine_def=AsyncMock(return_value={"kind": "research"}),
    )
    assert graph.internal_nodes[ids["engine"]].parameters["engine_input"] == "Go actual"
    assert graph.internal_nodes[ids["review"]].parameters["instruction"] == "Review actual"
    early = build_early_graph(definition)
    assert [n["prompt"] for n in early["nodes"]] == ["Review {topic}", "Go {topic}"]


@pytest.mark.parametrize(
    ("case", "field", "node"),
    [
        ("unknown", "extra", None),
        ("missing-unused", "unused", None),
        ("undeclared", "other", "review"),
        ("unbound", "topic", "review"),
        ("assembled", "topic", "review"),
        ("sensitive", "topic", "review"),
    ],
)
async def test_run_endpoint_reports_binding_evidence_without_opening_session(
    monkeypatch, case, field, node
):
    from unittest.mock import Mock

    from fastapi import HTTPException

    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    definition = spec()
    supplied = {"topic": "secret-payload"}
    if case == "unknown":
        supplied["extra"] = "secret-payload"
    elif case == "missing-unused":
        definition["inputs"]["unused"] = {"type": "integer", "required": True}
    elif case == "undeclared":
        definition["nodes"][0]["config"]["prompt"] = "{other}"
    elif case == "unbound":
        definition["inputs"]["topic"]["required"] = False
        supplied = {}
    elif case == "assembled":
        definition["inputs"]["topic"] = {"type": "string"}
        definition["nodes"][0]["config"]["prompt"] = "{topic}{topic}"
        supplied["topic"] = "x" * (MAX_SPEC_PROMPT_CHARS // 2 + 1)
    else:
        definition["inputs"]["topic"]["sensitive"] = True

    session = Mock(side_effect=AssertionError("session constructed before binding"))
    monkeypatch.setattr("lionagi.session.session.Session", session)
    monkeypatch.setattr(
        workflow_defs, "get_workflow_def", AsyncMock(return_value={"spec_json": definition})
    )
    with pytest.raises(HTTPException) as failure:
        await workflow_defs.run_workflow_def_route(
            "existing", workflow_defs.RunWorkflowDefRequest(inputs=supplied)
        )
    assert failure.value.status_code == 422
    assert field in failure.value.detail["error"]
    assert failure.value.detail["node_id"] == node
    assert "secret-payload" not in str(failure.value.detail)
    session.assert_not_called()
