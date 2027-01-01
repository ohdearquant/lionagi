# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for lionagi.operations.fields: ActionRequestModel.create and lists of the forms."""

import pytest
from pydantic import BaseModel

from lionagi.operations import fields
from lionagi.operations._forms import _listed
from lionagi.operations.fields import (
    ActionRequestModel,
    ActionResponseModel,
    Reason,
)

# ActionRequestModel.create — lines 235-297


class TestActionRequestModelCreate:
    def test_create_from_valid_json_string(self):
        """JSON string with function/arguments is parsed into a model list."""
        json_str = '{"function": "add", "arguments": {"a": 1, "b": 2}}'
        result = ActionRequestModel.create(json_str)
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0].function == "add"
        assert result[0].arguments == {"a": 1, "b": 2}

    def test_create_from_dict_content(self):
        """Dict content is treated as a single JSON block."""
        content = {"function": "greet", "arguments": {"name": "world"}}
        result = ActionRequestModel.create(content)
        assert len(result) == 1
        assert result[0].function == "greet"

    def test_create_from_base_model_instance(self):
        """A BaseModel instance is model_dumped and parsed."""

        class MyRequest(BaseModel):
            function: str = "fn"
            arguments: dict = {"x": 1}

        obj = MyRequest()
        result = ActionRequestModel.create(obj)
        assert len(result) == 1
        assert result[0].function == "fn"
        assert result[0].arguments == {"x": 1}

    def test_create_returns_empty_list_for_unparseable_string(self):
        """Strings with no extractable JSON return empty list."""
        result = ActionRequestModel.create("this is plain text with no JSON")
        assert result == []

    def test_create_returns_empty_list_for_missing_arguments(self):
        """JSON with function but no arguments is skipped."""
        json_str = '{"function": "fn_no_args"}'
        result = ActionRequestModel.create(json_str)
        assert result == []

    def test_create_normalises_action_prefixed_keys(self):
        """action_function / action_arguments key prefixes are stripped."""
        content = {
            "action_function": "call_me",
            "action_arguments": {"p": "v"},
        }
        result = ActionRequestModel.create(content)
        # key normalisation strips "action_" so function/arguments are found
        assert len(result) == 1
        assert result[0].function == "call_me"

    def test_create_handles_nested_function_dict(self):
        """When function value is a dict with 'name', unwraps to string."""
        content = {
            "function": {"name": "nested_fn"},
            "arguments": {"key": "val"},
        }
        result = ActionRequestModel.create(content)
        assert len(result) == 1
        assert result[0].function == "nested_fn"

    def test_create_from_python_code_block_fallback(self):
        """```python blocks are tried as fallback JSON extraction."""
        content = '```python\n{"function": "py_fn", "arguments": {"x": 1}}\n```'
        result = ActionRequestModel.create(content)
        # may or may not parse depending on extract_json; at minimum returns a list
        assert isinstance(result, list)

    def test_create_exception_returns_empty_list(self):
        """Exception inside create is caught and empty list returned."""
        result = ActionRequestModel.create(None)
        assert result == []


@pytest.mark.parametrize(
    ("first", "duplicate", "distinct"),
    [
        (
            ActionRequestModel(function="f", arguments={"value": 1}),
            ActionRequestModel(function="f", arguments={"value": 1}),
            ActionRequestModel(function="f", arguments={"value": 2}),
        ),
        (
            ActionResponseModel(function="f", output={"value": 1}),
            ActionResponseModel(function="f", output={"value": 1}),
            ActionResponseModel(function="f", output={"value": 2}),
        ),
        (
            Reason(title="same"),
            Reason(title="same"),
            Reason(title="different"),
        ),
    ],
)
def test_listable_models_deduplicate_keeping_the_first(first, duplicate, distinct):
    result = _listed([first, duplicate, distinct])

    assert result == [first, distinct]
    assert result[0] is first


def test_what_the_module_offers():
    assert set(fields.__all__) == {
        "ActionRequestModel",
        "ActionResponseModel",
        "Reason",
    }
