"""Tool registration in a module with postponed annotations."""

from __future__ import annotations

from lionagi.libs.schema.function_to_schema import function_to_schema
from lionagi.protocols.action.manager import ActionManager
from lionagi.protocols.action.tool import Tool


def test_postponed_parameters_match_concrete_tool_schemas():
    def sample(
        text: str, count: int, ratio: float, flag: bool, items: list, data: dict, pair: tuple
    ):
        return text

    deferred = Tool(func_callable=sample).tool_schema
    manager = ActionManager()
    manager.register_tool(sample)
    assert manager.registry["sample"].tool_schema == deferred

    sample.__annotations__ = dict(
        text=str, count=int, ratio=float, flag=bool, items=list, data=dict, pair=tuple
    )
    assert deferred == Tool(func_callable=sample).tool_schema
    props = deferred["function"]["parameters"]["properties"]
    assert [p["type"] for p in props.values()] == [
        "string",
        "number",
        "number",
        "boolean",
        "array",
        "object",
        "array",
    ]


def test_postponed_containers_keep_their_outer_type():
    def sample(items: list[str], data: dict[str, list[int]], pair: tuple[int, ...]):
        pass

    props = function_to_schema(sample)["function"]["parameters"]["properties"]
    assert {k: v["type"] for k, v in props.items()} == {
        "items": "array",
        "data": "object",
        "pair": "array",
    }


def test_custom_parameter_matches_with_and_without_postponement():
    class MyModel:
        pass

    # Compile the same fixed definition with and without this module's future flag.
    source = "def sample(item: MyModel): pass"
    concrete = {"MyModel": MyModel}
    deferred = {"MyModel": MyModel}
    exec(compile(source, "<concrete>", "exec", dont_inherit=True), concrete)
    exec(compile(source, "<postponed>", "exec"), deferred)
    assert concrete["sample"].__annotations__["item"] is MyModel
    sample = deferred["sample"]
    assert sample.__annotations__["item"] == "MyModel"

    expected = function_to_schema(concrete["sample"])
    assert expected["function"]["parameters"]["properties"]["item"]["type"] == "MyModel"
    assert function_to_schema(sample) == expected
    sample.__annotations__["item"] = "'MyModel'"
    assert function_to_schema(sample) == expected


def test_postponed_types_are_inferred_independently_without_evaluation(monkeypatch):
    def sample(effect, missing, malformed, union, qualified, keyword, quoted, known: bool):
        pass

    calls = []
    monkeypatch.setitem(globals(), "_probe", lambda: calls.append(True) or int)
    sample.__annotations__.update(
        effect="_probe()",
        missing="Absent",
        malformed="list[",
        union="list[int] | dict[str, str]",
        qualified="models.MyModel",
        keyword="class",
        quoted="'int'",
    )
    params = function_to_schema(sample)["function"]["parameters"]
    assert calls == []
    assert {k: v["type"] for k, v in params["properties"].items()} == {
        "effect": "string",
        "missing": "Absent",
        "malformed": "string",
        "union": "string",
        "qualified": "string",
        "keyword": "string",
        "quoted": "number",
        "known": "boolean",
    }
