import pytest

from lionagi.protocols.action.tool import Tool


# Helper functions - not test cases
def example_func(x: int, y: str = "default") -> str:
    """Function with docstring.

    Args:
        x: An integer parameter
        y: A string parameter with default

    Returns:
        A string result
    """
    return f"{x}-{y}"


# Actual test cases
def test_tool_initialization():
    tool = Tool(func_callable=example_func)
    assert callable(tool.func_callable)
    assert tool.func_callable == example_func
    assert tool.tool_schema is not None
    assert "function" in tool.tool_schema
    assert tool.tool_schema["function"]["name"] == "example_func"


def test_tool_validation():
    # Test non-callable function
    with pytest.raises(ValueError):
        Tool(func_callable="not_callable")

    # Test lambda function
    lambda_func = lambda x: x
    tool = Tool(func_callable=lambda_func)
    assert tool.func_callable.__name__ == "<lambda>"


def test_tool_function_name():
    tool = Tool(func_callable=example_func)
    assert tool.function == "example_func"


def test_tool_str_representation():
    tool = Tool(func_callable=example_func)
    str_rep = str(tool)
    assert "id" in str_rep
    assert "created_at" in str_rep
    assert "tool_schema" in str_rep


def test_only_a_parameter_without_a_default_is_required():
    tool = Tool(func_callable=example_func)
    assert set(tool.tool_schema["function"]["parameters"]["properties"]) == {"x", "y"}
    assert tool.required_fields == tool.minimum_acceptable_fields == {"x"}


def test_the_rest_of_the_arguments_is_required_by_no_name():
    def find(x, *places, y=1, **options):
        return x

    given = {"function": {"name": "find", "parameters": {}}}
    tool = Tool(func_callable=find, tool_schema=given)
    assert tool.minimum_acceptable_fields == {"x"} and tool.required_fields == set()
    with pytest.raises(TypeError, match="'places' collects extra positional arguments"):
        Tool(func_callable=find)


def test_tool_strict_func_call():

    def sample_func(a: int) -> int:
        return a + 1

    tool = Tool(func_callable=sample_func, strict_func_call=True)
    assert tool.strict_func_call is True, "strict_func_call should be set to True."

    # Change strict_func_call
    tool.strict_func_call = False
    assert tool.strict_func_call is False, "strict_func_call should now be False."


def test_tool_to_dict():

    def sample_func(a: int, b: int = 0) -> int:
        return a + b

    tool = Tool(func_callable=sample_func)
    serialized = tool.to_dict()

    # Basic checks on the serialized dict
    assert "function" in serialized, "Serialized dict should contain 'function' key."
    assert serialized["function"] == "sample_func", (
        f"Expected function name 'sample_func', got {serialized['function']}"
    )
    assert "id" in serialized, "The base Element fields (id, etc.) should be in the dict."
    assert "created_at" in serialized, (
        "The base Element fields (created_at, etc.) should be in the dict."
    )
    # Make sure excluded fields are not serialized
    assert "func_callable" not in serialized, "func_callable should be excluded from the dict."


def test_tool_from_dict_not_implemented():
    with pytest.raises(NotImplementedError):
        Tool.from_dict({"fake": "data"})


@pytest.mark.parametrize("name", ["preprocessor", "postprocessor"])
def test_a_function_run_around_the_call_is_refused_by_name(name):
    def read(path: str) -> str:
        """Reads."""
        return path

    with pytest.raises(TypeError, match=f"no longer accepts '{name}': put what it does"):
        Tool(func_callable=read, **{name: lambda given: given})


def test_a_servers_command_is_refused_by_name():
    with pytest.raises(TypeError, match="no longer accepts 'mcp_config': load_mcp_tools returns"):
        Tool(mcp_config={"read": {"command": "x"}})
