# Copyright (c) 2026, HaiyangLi
# SPDX-License-Identifier: Apache-2.0
"""Public fixed-workflow admission and output contracts."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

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


@pytest.fixture
def save_definition(tmp_path, monkeypatch):
    from lionhub.state import db as store

    monkeypatch.setattr(
        store,
        "settings",
        store.settings.model_copy(update={"LIONAGI_STATE_DB_URL": str(tmp_path / "bindings.db")}),
    )

    async def save(spec, def_id="example"):
        async with store.StateDB() as db:
            await db.create_workflow_def({"id": def_id, "name": def_id, "spec_json": spec})

    return save


def test_typed_definition_is_accepted_at_save():
    workflow_defs._validate_spec(spec())


async def test_missing_field_is_refused_before_session_creation(monkeypatch, save_definition):
    await save_definition(spec())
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
async def test_invalid_field_reports_node_before_admission(
    monkeypatch, save_definition, changes, value, message
):
    definition = spec()
    definition["inputs"]["topic"] = {"required": True, **changes}
    await save_definition(definition)
    setup = AsyncMock(side_effect=AssertionError("binding errors cannot create a session"))
    monkeypatch.setattr(workflow_run, "_setup_run_persist", setup)
    with pytest.raises(WorkflowCompileError, match=message) as error:
        await workflow_run.run_workflow_def("example", {"topic": value})
    assert error.value.node_id == "review"
    assert "topic" in error.value.message
    assert "do-not-disclose" not in error.value.message
    setup.assert_not_awaited()


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("string", "private\ud800"),
        ("object", {"private\udc00": "text"}),
        ("array", [{"name": "private\udfff"}]),
        ("number", float("nan")),
        ("number", float("inf")),
        ("number", float("-inf")),
    ],
    ids=["high", "key", "nested-low", "nan", "positive", "negative"],
)
def test_workflow_default_and_input_reject_the_same_scalars(kind, value):
    from lionagi_studio.services._workflow_bindings import _bind_inputs

    definition = spec()
    definition["inputs"]["topic"] = {"type": kind, "default": value}
    with pytest.raises(ValueError, match="topic") as default:
        workflow_defs._validate_spec(definition)
    assert "private" not in str(default.value)
    definition["inputs"]["topic"] = {"type": kind, "required": True}
    with pytest.raises(WorkflowCompileError, match="topic") as supplied:
        _bind_inputs(definition, {"topic": value})
    assert supplied.value.node_id == "review"
    assert "private" not in supplied.value.message


def test_workflow_integer_binding_preserves_digits_and_type():
    from lionagi_studio.services._workflow_bindings import _bind_inputs

    definition = spec()
    definition["inputs"]["topic"] = {"type": "integer", "required": True}
    for number in (9007199254740991, 9007199254740992, 9007199254740993):
        for value in (number, -number):
            bound = _bind_inputs(definition, {"topic": value})
            assert bound["nodes"][0]["config"]["prompt"] == f"Review {value}"
    for invalid in ("9007199254740993", 9007199254740993.0):
        with pytest.raises(WorkflowCompileError, match="integer"):
            _bind_inputs(definition, {"topic": invalid})


def test_workflow_finite_defaults_match_supplied_inputs():
    from lionagi_studio.services._workflow_bindings import _bind_inputs

    definition = spec()
    values = [0, -0.0, 0.125, "\U0001f310"]
    definition["inputs"]["topic"] = {"type": "array", "default": values}
    workflow_defs._validate_spec(definition)
    bound = _bind_inputs(definition, {})
    assert bound == _bind_inputs(definition, {"topic": values})
    assert bound["nodes"][0]["config"]["prompt"] == 'Review [0,0,0.125,"\U0001f310"]'


def test_binding_is_literal_canonical_and_preserves_falsy_inputs():
    from lionagi_studio.services._workflow_bindings import _bind_inputs

    definition = spec()
    definition["inputs"] = {
        "n": {"type": "integer", "required": True},
        "yes": {"type": "boolean", "required": True},
        "empty": {"type": "string", "required": True},
        "obj": {"type": "object", "required": True},
        "arr": {"type": "array", "required": True},
        "fallback": {"type": "string", "default": "{n}"},
    }
    template = "{n}:{yes}:{empty}:{obj}:{arr}:{fallback}:{n.x}:{obj[0]}:{}"
    definition["nodes"][0]["config"]["prompt"] = template
    bound = _bind_inputs(
        definition,
        {"n": 0, "yes": False, "empty": "", "obj": {"z": 1.0, "a": 2}, "arr": [False, -0.0]},
    )
    assert (
        bound["nodes"][0]["config"]["prompt"]
        == '0:false::{"a":2,"z":1}:[false,0]:{n}:{n.x}:{obj[0]}:{}'
    )
    assert definition["nodes"][0]["config"]["prompt"] == template


@pytest.mark.parametrize("version", [None, 0, 3, 1.0, 2.0, "2", True])
def test_save_requires_integer_schema_version(version):
    definition = spec()
    definition["version"] = version
    with pytest.raises(ValueError, match="version"):
        workflow_defs._validate_spec(definition)


@pytest.mark.parametrize("required", [True, False])
async def test_explicit_null_never_takes_a_default_before_session_creation(
    required, save_definition, monkeypatch
):
    definition = spec()
    declaration = {"type": "string", "required": required}
    if not required:
        declaration["default"] = "safe default"
    definition["inputs"]["topic"] = declaration
    await save_definition(definition)
    setup = AsyncMock()
    monkeypatch.setattr(workflow_run, "_setup_run_persist", setup)
    with pytest.raises(WorkflowCompileError, match="topic must have type string") as failure:
        await workflow_run.run_workflow_def("example", {"topic": None})
    assert failure.value.node_id == "review"
    setup.assert_not_awaited()


@pytest.mark.parametrize(
    "declaration",
    [
        {"type": "string"},
        {"type": "string", "required": True, "default": "same"},
        {"type": "string", "sensitive": True},
    ],
)
def test_save_rejects_unbound_or_invalid_declarations(declaration):
    definition = spec()
    definition["inputs"]["topic"] = declaration
    with pytest.raises(ValueError, match="topic"):
        workflow_defs._validate_spec(definition)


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


def test_workflow_input_counts_the_root_and_multibyte_object_keys():
    from lionagi_studio.services._workflow_bindings import _bind_inputs
    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    definition = spec()
    definition["nodes"][0]["config"]["prompt"] = "{topic}"
    definition["inputs"]["topic"] = {"type": "object", "required": True}

    def bind(value):
        return _bind_inputs(definition, {"topic": value})["nodes"][0]["config"]["prompt"]

    wide = {f"é{i}": 0 for i in range(4095)}
    assert bind(wide).count(":0") == 4095
    with pytest.raises(WorkflowCompileError, match="4096 JSON values"):
        bind({**wide, "extra": 0})
    key = "é" * (MAX_SPEC_PROMPT_CHARS - len('{"":0}'))
    assert len(bind({key: 0})) == MAX_SPEC_PROMPT_CHARS
    with pytest.raises(WorkflowCompileError, match="characters"):
        bind({key + "é": 0})


async def test_workflow_prompt_combines_individually_valid_inputs(monkeypatch, save_definition):
    from lionagi_studio.services._workflow_bindings import _bind_inputs
    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    definition = spec()
    definition["nodes"][0]["config"]["prompt"] = "{first}{last}"
    definition["inputs"] = {k: {"type": "string", "required": True} for k in ("first", "last")}
    half = "x" * (MAX_SPEC_PROMPT_CHARS // 2)
    bound = _bind_inputs(definition, {"first": half, "last": half})
    assert bound["nodes"][0]["config"]["prompt"] == half + half
    await save_definition(definition)
    session = Mock()
    monkeypatch.setattr("lionagi.session.session.Session", session)
    with pytest.raises(WorkflowCompileError, match="assembled prompt") as failure:
        await workflow_run.run_workflow_def("example", {"first": half, "last": half + "y"})
    assert half not in str(failure.value)
    session.assert_not_called()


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
    definition["inputs"]["topic"] = {"type": "string", "required": True}
    with pytest.raises(WorkflowCompileError, match="assembled prompt") as failure:
        _bind_inputs(definition, {"topic": "x" * (MAX_SPEC_PROMPT_CHARS // 2 + 1)})
    assert failure.value.node_id == "review"


@pytest.mark.parametrize("source", ["input", "input_from"])
def test_large_integers_are_refused_before_encoding(source, monkeypatch):
    from lionagi_studio.services import _workflow_bindings as bindings
    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    encode = Mock(side_effect=AssertionError("encoded before the character check"))
    monkeypatch.setattr(bindings, "canonical_workflow_json", encode)
    # Each element encodes to 1,233 digits; 300 of them pass the value count.
    value = [2**4095] * 300
    with pytest.raises(ValueError, match=f"exceeds {MAX_SPEC_PROMPT_CHARS} characters"):
        if source == "input":
            bindings._encoded(value, "array", "numbers")
        else:
            bindings._encode_result(value)
    encode.assert_not_called()


@pytest.mark.parametrize("source", ["input", "input_from"])
def test_integers_one_digit_over_the_limit_are_refused_before_encoding(source, monkeypatch):
    from lionagi_studio.services import _workflow_bindings as bindings
    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    encode = Mock(side_effect=AssertionError("encoded before the character check"))
    monkeypatch.setattr(bindings, "canonical_workflow_json", encode)
    # 213 elements of 1,233 digits are 262,629 digits, past the limit, while 212 fit.
    value = [2**4095] * 213
    assert 212 * 1233 <= MAX_SPEC_PROMPT_CHARS < 213 * 1233
    with pytest.raises(ValueError, match=f"exceeds {MAX_SPEC_PROMPT_CHARS} characters"):
        if source == "input":
            bindings._encoded(value, "array", "numbers")
        else:
            bindings._encode_result(value)
    encode.assert_not_called()


def test_a_result_of_zeros_longer_than_the_limit_is_refused_before_encoding(monkeypatch):
    from lionagi_studio.services import _workflow_bindings as bindings
    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    encode = Mock(side_effect=AssertionError("encoded before the character check"))
    monkeypatch.setattr(bindings, "canonical_workflow_json", encode)
    with pytest.raises(ValueError, match=f"exceeds {MAX_SPEC_PROMPT_CHARS} characters"):
        bindings._encode_result([0] * (MAX_SPEC_PROMPT_CHARS + 1))
    encode.assert_not_called()


def test_each_integer_counts_exactly_the_digits_it_is_written_with():
    from lionagi_studio.services._workflow_bindings import _check_json

    values = {0, 2**4096 - 1}
    for bits in range(1, 4097):
        values.update((2 ** (bits - 1), 2**bits - 1))
    for exponent in range(1, 1234):
        values.update((10**exponent - 1, 10**exponent))
    for magnitude in values:
        if magnitude.bit_length() > 4096:
            continue
        for value in (magnitude, -magnitude):
            written = len(str(value))
            _check_json(value, None, "n", max_chars=written)
            with pytest.raises(ValueError, match=f"exceeds {written - 1} characters"):
                _check_json(value, None, "n", max_chars=written - 1)


def test_large_integers_whose_encoding_fits_are_accepted():
    from lionagi_studio.services._workflow_bindings import _encoded
    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    fits = [2**4095] * 212
    text = _encoded(fits, "array", "numbers")
    assert len(text) == 212 * 1234 + 1 <= MAX_SPEC_PROMPT_CHARS
    negative = _encoded([-(2**4096 - 1)] * 200, "array", "numbers")
    assert len(negative) == 200 * 1236 + 1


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
    assert _select_outputs(outputs, ids, {"review-op": "ok", "other-op": None}) == {
        "report": "ok",
        "extra": None,
    }
    with pytest.raises(WorkflowCompileError, match="missing required output report") as missing:
        _select_outputs(outputs, ids, {"review-op": None})
    assert missing.value.node_id == "review"
    for results in ({}, {"review-op": False}):
        with pytest.raises(WorkflowCompileError, match="report") as failure:
            _select_outputs(outputs, ids, results)
        assert failure.value.node_id == "review"


def test_output_selection_bounds_nesting_but_not_size_or_value_count():
    import json

    from lionagi_studio.services._workflow_bindings import _MAX_ITEMS, _select_outputs
    from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

    outputs = {"report": {"from_node": "review", "type": "array"}}
    ids = {"review": "review-op"}
    for value in (
        list(range(_MAX_ITEMS + 1)),
        ["x" * (MAX_SPEC_PROMPT_CHARS + 1)],
        json.loads("[" * 32 + "]" * 32),
    ):
        assert _select_outputs(outputs, ids, {"review-op": value}) == {"report": value}
    with pytest.raises(
        WorkflowCompileError, match="output report from node review exceeds depth 32"
    ) as failure:
        _select_outputs(outputs, ids, {"review-op": json.loads("[" * 33 + "]" * 33)})
    assert failure.value.node_id == "review"
    with pytest.raises(WorkflowCompileError, match="must have type array"):
        _select_outputs(outputs, ids, {"review-op": {"items": []}})
    with pytest.raises(WorkflowCompileError, match="finite JSON values"):
        _select_outputs(outputs, ids, {"review-op": [float("nan")]})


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
    with pytest.raises(ValueError, match=error):
        workflow_defs._validate_spec(definition)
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
    monkeypatch, save_definition, case, field, node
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
        definition["inputs"]["topic"] = {"type": "string", "required": True}
        definition["nodes"][0]["config"]["prompt"] = "{topic}{topic}"
        supplied["topic"] = "x" * (MAX_SPEC_PROMPT_CHARS // 2 + 1)
    else:
        definition["inputs"]["topic"]["sensitive"] = True

    session = Mock(side_effect=AssertionError("session constructed before binding"))
    monkeypatch.setattr("lionagi.session.session.Session", session)
    await save_definition(definition, "existing")
    with pytest.raises(HTTPException) as failure:
        await workflow_defs.run_workflow_def_route(
            "existing", workflow_defs.RunWorkflowDefRequest(inputs=supplied)
        )
    assert failure.value.status_code == 422
    assert field in failure.value.detail["error"]
    assert failure.value.detail["node_id"] == node
    assert "secret-payload" not in str(failure.value.detail)
    session.assert_not_called()
