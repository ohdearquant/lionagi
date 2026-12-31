"""Tool registration in a module with postponed annotations."""

from __future__ import annotations

import typing
from types import ModuleType

import pytest

from lionagi import Branch
from lionagi.libs.schema.function_to_schema import function_to_schema
from lionagi.protocols.action.tool import Tool


def _tools(*tools):
    """The tools of a new Branch, holding these."""
    made = Branch()._action_manager
    for tool in tools:
        made.register_tool(tool)
    return made


def test_postponed_parameters_match_concrete_tool_schemas():
    def sample(
        text: str, count: int, ratio: float, flag: bool, items: list, data: dict, pair: tuple
    ):
        return text

    deferred = Tool(func_callable=sample).tool_schema
    manager = _tools()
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

    models = ModuleType("models")
    models.MyModel = MyModel

    # Compile the same fixed definition with and without this module's future flag.
    source = "def sample(item: MyModel, other: models.MyModel): pass"
    concrete = {"MyModel": MyModel, "models": models}
    deferred = concrete.copy()
    exec(compile(source, "<concrete>", "exec", dont_inherit=True), concrete)
    exec(compile(source, "<postponed>", "exec"), deferred)
    assert concrete["sample"].__annotations__["item"] is MyModel
    assert concrete["sample"].__annotations__["other"] is MyModel
    sample = deferred["sample"]
    assert sample.__annotations__["item"] == "MyModel"
    assert sample.__annotations__["other"] == "models.MyModel"

    expected = function_to_schema(concrete["sample"])
    props = expected["function"]["parameters"]["properties"]
    assert props["item"]["type"] == props["other"]["type"] == "MyModel"
    assert function_to_schema(sample) == expected
    sample.__annotations__["item"] = "'MyModel'"
    sample.__annotations__["other"] = "'models.MyModel'"
    assert function_to_schema(sample) == expected


def test_postponed_types_are_inferred_independently_without_evaluation(monkeypatch):
    def sample(
        effect,
        missing,
        malformed,
        union,
        qualified,
        deep,
        call,
        result,
        generic,
        box,
        keyword,
        quoted,
        known: bool,
    ):
        pass

    calls = []
    monkeypatch.setitem(globals(), "_probe", lambda: calls.append(True) or int)
    sample.__annotations__.update(
        effect="_probe()",
        missing="Absent",
        malformed="list[",
        union="list[int] | dict[str, str]",
        qualified="models.MyModel",
        deep="a.b.MyModel",
        call="mod.make()",
        result="_probe().models.MyModel",
        generic="models.Box[int]",
        box="Box[int]",
        keyword="class",
        quoted="'int'",
    )
    params = function_to_schema(sample)["function"]["parameters"]
    assert calls == []
    either = params["properties"].pop("union")
    assert [one["type"] for one in either["anyOf"]] == ["array", "object"]
    assert {k: v["type"] for k, v in params["properties"].items()} == {
        "effect": "string",
        "missing": "Absent",
        "malformed": "string",
        "qualified": "MyModel",
        "deep": "MyModel",
        "call": "string",
        "result": "string",
        "generic": "string",
        "box": "string",
        "keyword": "string",
        "quoted": "number",
        "known": "boolean",
    }


NUMBER, TEXT, NULL = ({"type": name} for name in ("number", "string", "null"))
MAYBE = {"anyOf": [NUMBER, NULL]}
ONE_OF = {"anyOf": [{"enum": ["a", 2]}, NUMBER]}
OBJECT, TRUTH = {"type": "object"}, {"type": "boolean"}
ANYTHING = {"anyOf": [TEXT, NUMBER, TRUTH, OBJECT, {"type": "array", "items": {}}, NULL]}


def array(items, count=None, order=None):
    schema = {"type": "array", "items": items}
    if count is not None:
        schema |= {"minItems": count, "maxItems": count}
    return schema | {"description": f"in this order: {order}"} if order else schema


class Item:
    pass


@pytest.mark.parametrize(
    ("spelled", "schema"),
    [
        ("int | None", MAYBE),
        ("None | int", {"anyOf": [NULL, NUMBER]}),
        ("Optional[int]", MAYBE),
        ("typing.Optional[int]", MAYBE),
        ("Optional['int']", MAYBE),
        ("Optional[int | str]", {"anyOf": [NUMBER, TEXT, NULL]}),
        ("Union[int, str, None]", {"anyOf": [NUMBER, TEXT, NULL]}),
        ("int | float", NUMBER),  # one JSON type, so nothing to choose from
        ("Item | None", {"anyOf": [{"type": "Item"}, NULL]}),
        ("None", NULL),
        ("Literal['a', 'b']", {**TEXT, "enum": ["a", "b"]}),
        ("Literal['a'] | None", {"anyOf": [{**TEXT, "enum": ["a"]}, NULL]}),
        ("Literal['a', 1, None]", {"enum": ["a", 1, None]}),
        ("Annotated[int | None, 'how many']", MAYBE),
        ("list", array({})),
        ("list[int]", array(NUMBER)),
        ("List[int]", array(NUMBER)),
        ("list['int']", array(NUMBER)),
        ("List['int']", array(NUMBER)),
        ("list[int | None]", array(MAYBE)),
        ("list[list[str]] | None", {"anyOf": [array(array(TEXT)), NULL]}),
        ("list[Any]", array({})),
        ("tuple[int, ...]", array(NUMBER)),
        ("tuple", array({})),
        ("Tuple", array({})),
        ("tuple[()]", array({}, 0)),
        ("Tuple[()]", array({}, 0)),
        ("tuple[int]", array(NUMBER, 1)),
        ("tuple[int, int]", array(NUMBER, 2)),
        ("tuple[int, str]", array({"anyOf": [NUMBER, TEXT]}, 2, "number, string")),
        ("typing.Tuple[str, int]", array({"anyOf": [TEXT, NUMBER]}, 2, "string, number")),
        ("tuple[int | None, Any]", array({}, 2, "number or null, anything")),
        ("tuple[Literal['a', 2], int]", array(ONE_OF, 2, '"a" or 2, number')),
        ("list[tuple[int, str]]", array(array({"anyOf": [NUMBER, TEXT]}, 2, "number, string"))),
        ("dict[str, int]", {"type": "object"}),
        ("typing.Dict[str, int]", {"type": "object"}),
        ("Any", ANYTHING),
        ("typing.Any", ANYTHING),
        ("Any | None", ANYTHING),
        ("Optional[Any]", ANYTHING),
        ("Union[Any, Literal[b'a']]", ANYTHING),
        # What JSON has no value for is sent as a parameter without an annotation is.
        ("Literal[b'a']", TEXT),
        ("Literal[b'a'] | Literal[b'b']", TEXT),
        ("Literal[b'a'] | int", {"anyOf": [TEXT, NUMBER]}),
        ("Union[int, Literal[b'a'], None]", {"anyOf": [NUMBER, TEXT, NULL]}),
        ("list[int | Literal[b'a']]", array({"anyOf": [NUMBER, TEXT]})),
        ("list[Literal[b'a']]", array(TEXT)),
        ("tuple[int, Literal[b'a']]", array({"anyOf": [NUMBER, TEXT]}, 2, "number, string")),
    ],
)
@pytest.mark.parametrize("postponed", [False, True])
def test_a_typing_construct_gives_a_json_schema(spelled, schema, postponed):
    names = {**vars(typing), "typing": typing, "Item": Item}
    source = f"def sample(item: {spelled}): pass"
    flags = {} if postponed else {"dont_inherit": True}
    exec(compile(source, "<sample>", "exec", **flags), names)
    assert isinstance(names["sample"].__annotations__["item"], str) is postponed
    params = function_to_schema(names["sample"])["function"]["parameters"]
    assert params["properties"] == {"item": {"description": None, **schema}}
    assert params["required"] == ["item"]


def test_a_schema_is_the_callers_to_change():
    def sample(item: typing.Any):
        pass

    def given():
        return function_to_schema(sample)["function"]["parameters"]["properties"]["item"]

    given()["anyOf"].clear()
    assert given() == {"description": None, **ANYTHING}


def test_a_deeply_nested_tuple_is_read_once():
    nested = int
    for _ in range(60):
        nested = tuple[nested, str]

    def sample(item):
        pass

    sample.__annotations__["item"] = nested
    schema = function_to_schema(sample)["function"]["parameters"]["properties"]["item"]
    for _ in range(60):
        assert schema["minItems"] == 2
        schema = schema["items"]["anyOf"][0]
    assert schema == NUMBER


def test_the_order_of_a_tuple_is_said_after_what_the_docstring_says():
    def sample(pair: tuple[str, int], point: tuple[float, float]):
        """Looks up.

        Args:
            pair: a name and an age
            point: where it is
        """

    given = function_to_schema(sample)["function"]["parameters"]["properties"]
    assert given["pair"]["description"] == "a name and an age (in this order: string, number)"
    assert given["point"]["description"] == "where it is"
