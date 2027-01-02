"""`Tool`, what a model is told of a function, and `FunctionCalling`, the record of one call of it."""

import pytest

from lionagi.conversation._tools import FunctionCalling
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.generic.event import EventStatus


def find(title: str, count: int = 3) -> str:
    """Finds a book.

    Args:
        title: what to look for
    """
    return f"{title} {count}"


def test_a_tool_is_told_by_its_function():
    tool = Tool(func_callable=find)
    assert tool.function == "find" and tool.func_callable is find
    function = tool.tool_schema["function"]
    assert function["name"] == "find" and function["description"] == "Finds a book."
    assert set(function["parameters"]["properties"]) == {"title", "count"}
    assert function["parameters"]["required"] == ["title"]
    assert Tool(func_callable=lambda x: x).function == "<lambda>"


def test_a_tool_is_written_without_its_function_and_not_read_back():
    tool = Tool(func_callable=find)
    written = tool.to_dict()
    assert written["function"] == "find" and written["tool_schema"] == tool.tool_schema
    assert {"id", "created_at"} <= written.keys() and "func_callable" not in written
    assert str(tool.id) in str(tool)
    with pytest.raises(NotImplementedError):
        Tool.from_dict(written)


def test_a_function_that_takes_any_arguments_needs_a_schema_of_its_own():
    def find(x, *places, y=1, **options):
        return x

    given = {"function": {"name": "find", "parameters": {}}}
    assert Tool(func_callable=find, tool_schema=given).tool_schema == given
    with pytest.raises(TypeError, match="'places' collects extra positional arguments"):
        Tool(func_callable=find)


@pytest.mark.parametrize(
    "schema",
    [{}, {"name": "find"}, {"function": "find"}, {"function": {}}, {"function": {"name": ""}}],
)
def test_a_schema_that_names_no_function_is_refused(schema):
    with pytest.raises(ValueError, match="tool_schema names its function"):
        Tool(func_callable=find, tool_schema=schema)


@pytest.mark.parametrize("name", ["preprocessor", "postprocessor"])
def test_a_function_run_around_the_call_is_refused_by_name(name):
    with pytest.raises(TypeError, match=f"no longer accepts '{name}': put what it does"):
        Tool(func_callable=find, **{name: lambda given: given})


def test_what_is_no_function_is_refused():
    with pytest.raises(TypeError, match="no longer accepts 'mcp_config': load_mcp_tools returns"):
        Tool(mcp_config={"read": {"command": "x"}})
    with pytest.raises(ValueError, match="callable"):
        Tool(func_callable="find")


def test_a_call_that_has_not_run_is_pending():
    tool = Tool(func_callable=find)
    call = FunctionCalling(func_tool=tool, arguments={"title": "x"})
    assert (call.func_tool, call.function, call.arguments) == (tool, "find", {"title": "x"})
    assert call.status is EventStatus.PENDING
    for text in (str(call), repr(call)):
        assert "find" in text and "{'title': 'x'}" in text
