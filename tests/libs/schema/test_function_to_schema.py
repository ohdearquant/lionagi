# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`function_to_schema`: a model is told of a function what its calls are validated against."""

from __future__ import annotations

import json
import warnings
from collections.abc import Callable
from enum import Enum
from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel, Field
from pydantic_core import core_schema

from lionagi.libs.schema.function_to_schema import FunctionSchema, function_to_schema
from lionagi.protocols.action.tool import Tool


class Form(BaseModel):
    title: str


def find(title: str, count: int = 3, tags=None):
    """Finds a book by its title,
    author or year.

    Args:
        title: what to look for
        count: how many
    """


def _told(function, **given):
    return function_to_schema(function, **given)["function"]


def test_a_function_gives_its_name_its_description_and_its_parameters():
    schema = {
        "name": "find",
        "description": "Finds a book by its title, author or year.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "what to look for"},
                "count": {"type": "integer", "description": "how many", "default": 3},
                "tags": {"default": None},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
        "strict": None,
    }
    assert function_to_schema(find) == {"type": "function", "function": schema}
    made = function_to_schema(find, return_obj=True)
    assert isinstance(made, FunctionSchema) and made.model_dump() == schema


def test_a_strict_schema_asks_for_every_field():
    class Place(BaseModel):
        shelf: str
        row: int = 1

    def put(title: str, at: Place, count: int = 3, tag: str | None = None):
        pass

    put.__annotations__["at"] = Place
    given = _told(put, strict=True)
    assert given["strict"] is True
    assert given["parameters"] == {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "at": {"$ref": "#/$defs/Place"},
            "count": {"type": "integer"},
            "tag": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        },
        "required": ["title", "at", "count", "tag"],
        "additionalProperties": False,
        "$defs": {
            "Place": {
                "title": "Place",
                "type": "object",
                "properties": {"shelf": {"type": "string"}, "row": {"type": "integer"}},
                "required": ["shelf", "row"],
                "additionalProperties": False,
            }
        },
    }
    assert _told(put)["parameters"]["required"] == ["title", "at"]


def test_a_strict_schema_of_a_class_asks_for_every_field_and_a_given_one_stays():
    class Inner(BaseModel):
        deep: int = 1

    class Ask(BaseModel):
        q: str
        n: int = 3
        inner: Inner = Inner()

    for given in (_told(Ask, strict=True), _told(find, request_options=Ask, strict=True)):
        told = given["parameters"]
        assert given["strict"] is True and told["required"] == ["q", "n", "inner"]
        assert told["$defs"]["Inner"]["required"] == ["deep"]
        for form in (told, told["$defs"]["Inner"]):
            assert form["additionalProperties"] is False
            assert not any("default" in one for one in form["properties"].values())
    assert _told(Ask)["parameters"] == Ask.model_json_schema()

    def count(by_name: dict[str, int]):
        pass

    told = _told(count, strict=True)["parameters"]
    mapping = {"type": "object", "additionalProperties": {"type": "integer"}}
    assert told["properties"] == {"by_name": mapping}  # closed, it would take an empty one alone

    own = {"type": "object", "properties": {"q": {"type": "string", "default": ""}}}
    assert _told(find, request_options=own, strict=True)["parameters"] == own
    assert own["properties"] == {"q": {"type": "string", "default": ""}} and "required" not in own


def test_a_function_that_says_nothing_has_a_schema():
    given = _told(lambda: None)
    assert given["name"] == "<lambda>" and given["description"] is None
    assert given["parameters"]["properties"] == {} and given["parameters"]["required"] == []


def test_a_parameter_is_told_as_it_is_validated():
    def send(
        to: Annotated[str, Field(description="who", max_length=9)],
        how: Literal["now", "later"],
        form: Form,
        pair: tuple[int, str] | None = None,
    ):
        """Sends.

        Args:
            form: what to send
        """

    given = _told(send)["parameters"]
    assert given["required"] == ["to", "how", "form"]
    assert given["properties"]["to"] == {"type": "string", "description": "who", "maxLength": 9}
    assert given["properties"]["how"] == {"type": "string", "enum": ["now", "later"]}
    assert given["properties"]["form"] == {"$ref": "#/$defs/Form", "description": "what to send"}
    assert given["$defs"]["Form"]["properties"] == {"title": {"type": "string"}}
    assert [one["type"] for one in given["properties"]["pair"]["anyOf"]] == ["array", "null"]


def test_what_json_has_no_word_for_is_left_out():
    def each(do: Callable[[Any], Any], at: Any = object()):
        pass

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        given = _told(each)["parameters"]
    assert given["properties"] == {"do": {}, "at": {}} and given["required"] == ["do"]


class Byte(Enum):
    HIGH = b"\xff"


class Raw(BaseModel):
    data: bytes = b"\xff"


class Mute:
    def __repr__(self):
        raise RuntimeError("no text")


ring = []
ring.append(ring)


@pytest.mark.parametrize(
    "default",
    [b"\xff", {b"\xff": 1}, Byte.HIGH, Raw(), Mute(), ring, float("inf"), float("nan")],
    ids=["bytes", "key", "enum", "model", "mute", "ring", "inf", "nan"],
)
def test_a_default_json_has_no_word_for_is_left_out_and_the_type_stays(default):
    def read(size: int = default, flags=default):
        pass

    tool = Tool(func_callable=read)
    given = tool.tool_schema["function"]["parameters"]
    assert given["properties"] == {"size": {"type": "integer"}, "flags": {}}
    assert given["required"] == []


def test_a_type_json_has_no_word_for_is_left_out_alone():
    def read(kind: Byte, one: Literal[b"\xff"], by_name: dict[str, Raw], size: int | None = None):
        pass

    given = _told(read)["parameters"]
    assert given["required"] == ["kind", "one", "by_name"]
    assert given["properties"]["one"] == {}
    assert given["properties"]["by_name"]["additionalProperties"] == {"$ref": "#/$defs/Raw"}
    assert given["$defs"]["Raw"]["properties"] == {"data": {"type": "string", "format": "binary"}}
    assert given["properties"]["size"]["default"] is None
    json.dumps(given, allow_nan=False)


def test_a_function_no_call_could_be_validated_for_is_refused():
    def gather(*places):
        pass

    def missing(at: Absent):  # noqa: F821
        pass

    def hidden(_at: int):
        pass

    def taken(model_config: int):
        pass

    for named in (hidden, taken):
        with pytest.raises(TypeError, match="cannot be a field of a pydantic model; rename it"):
            function_to_schema(named)
    with pytest.raises(TypeError, match="'places' collects extra positional arguments"):
        function_to_schema(gather)
    with pytest.raises(TypeError, match="cannot be resolved"):
        function_to_schema(missing)


class Broken:
    @classmethod
    def __get_pydantic_core_schema__(cls, source, handler):
        return core_schema.any_schema()

    @classmethod
    def __get_pydantic_json_schema__(cls, schema, handler):
        raise KeyError("no such unit")


def test_a_type_whose_own_schema_fails_is_refused_with_the_function_named():
    def measure(size: Broken):
        pass

    with pytest.raises(TypeError, match="parameters of 'measure': 'no such unit'") as no:
        function_to_schema(measure)
    assert isinstance(no.value.__cause__, KeyError)


def test_what_is_given_goes_before_the_docstring():
    given = _told(find, func_description="Looks.")
    assert given["description"] == "Looks."
    assert given["parameters"]["properties"]["count"]["description"] == "how many"
    given = _told(find, parametert_description={"tags": "only these"})
    assert given["description"] == "Finds a book by its title, author or year."
    said = {k: v.get("description") for k, v in given["parameters"]["properties"].items()}
    assert said == {"title": None, "count": None, "tags": "only these"}


def test_a_docstring_in_the_rest_style():
    def look(at: str):
        """Looks.

        :param at: where
        """

    given = _told(look, style="rest")["parameters"]["properties"]
    assert given == {"at": {"type": "string", "description": "where"}}


def test_the_parameters_may_be_given_as_a_schema_or_a_class():
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    assert _told(find, request_options=schema)["parameters"] == schema
    assert _told(find, request_options=Form)["parameters"] == Form.model_json_schema()
    assert FunctionSchema(name="find", parameters=None).to_dict()["function"]["parameters"] is None
    with pytest.raises(ValueError, match="Invalid model type: 3"):
        FunctionSchema(name="find", parameters=3)


def test_a_class_is_told_by_its_fields_and_only_its_own_docstring():
    given = _told(Form)
    assert given["parameters"] == Form.model_json_schema() and given["description"] is None
