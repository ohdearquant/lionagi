"""`function_to_schema`: the schema of a function, from its signature and its docstring. What each annotation
gives is in `test_postponed_tool_annotations.py`."""

import pytest
from pydantic import BaseModel

from lionagi.libs.schema.function_to_schema import FunctionSchema, function_to_schema


def find(title: str, count: int, tags):
    """Finds a book by its title,
    author or year.

    Args:
        title: what to look for
        count: how many
    """


class Form(BaseModel):
    title: str


def test_a_function_gives_its_name_its_description_and_its_parameters():
    schema = {
        "name": "find",
        "description": "Finds a book by its title, author or year.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "what to look for"},
                "count": {"type": "number", "description": "how many"},
                "tags": {"type": "string", "description": None},
            },
            "required": ["title", "count", "tags"],
        },
        "strict": None,
    }
    assert function_to_schema(find) == {"type": "function", "function": schema}
    made = function_to_schema(find, return_obj=True)
    assert isinstance(made, FunctionSchema) and made.model_dump() == schema
    assert function_to_schema(find, strict=True)["function"] == {**schema, "strict": True}


def test_a_function_that_says_nothing_has_a_schema():
    given = function_to_schema(lambda: None)["function"]
    assert given["name"] == "<lambda>" and given["description"] is None
    assert given["parameters"] == {"type": "object", "properties": {}, "required": []}


def test_what_is_given_goes_before_the_docstring():
    given = function_to_schema(find, func_description="Looks.")["function"]
    assert given["description"] == "Looks."
    assert given["parameters"]["properties"]["count"]["description"] == "how many"
    given = function_to_schema(find, parametert_description={"tags": "only these"})["function"]
    assert given["description"] == "Finds a book by its title, author or year."
    said = {name: one["description"] for name, one in given["parameters"]["properties"].items()}
    assert said == {"title": None, "count": None, "tags": "only these"}


def test_a_docstring_in_the_rest_style():
    def look(at: str):
        """Looks.

        :param at: where
        """

    given = function_to_schema(look, style="rest")["function"]["parameters"]["properties"]
    assert given == {"at": {"type": "string", "description": "where"}}


def test_the_parameters_may_be_given_as_a_schema_or_a_class():
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    given = function_to_schema(find, request_options=schema)["function"]
    assert given["parameters"] == schema
    given = function_to_schema(find, request_options=Form)["function"]
    assert given["parameters"] == Form.model_json_schema()
    assert FunctionSchema(name="find").to_dict()["function"]["parameters"] is None
    with pytest.raises(ValueError, match="Invalid model type: 3"):
        FunctionSchema(name="find", parameters=3)
