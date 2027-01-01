"""What the fields of a model hold, as the example of an answer is made of it."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, List

import pytest
from pydantic import BaseModel, Field

from lionagi.libs.schema.breakdown_pydantic_annotation import breakdown_pydantic_annotation
from lionagi.protocols.messages.instruction import InstructionContent


class Simple(BaseModel):
    name: str
    age: int | None = None


class Named(Simple):
    kind: ClassVar[str] = "named"
    _seen: int = 0
    title: Annotated[str, Field(min_length=1)]


class Holder(BaseModel):
    one: Named
    many: list[Simple]
    words: list[str]
    anything: list[Any]
    bare: list
    bare_of_typing: List  # noqa: UP006
    either: str | Simple
    other: Any


class Tree(BaseModel):
    name: str
    kids: list[Tree] = []


class Empty(BaseModel):
    pass


SIMPLE = {"name": str, "age": int | None}


def test_each_field_is_given_as_what_it_holds():
    class Outer(BaseModel):
        inner: Holder

    Outer.model_rebuild(_types_namespace={"Holder": Holder})
    held = {
        "one": {**SIMPLE, "title": str},
        "many": [SIMPLE],
        "words": [str],
        "anything": [Any],
        "bare": list,
        "bare_of_typing": [Any],
        "either": str | Simple,
        "other": Any,
    }
    assert breakdown_pydantic_annotation(Holder) == held
    assert breakdown_pydantic_annotation(Outer) == {"inner": held}
    assert breakdown_pydantic_annotation(Empty) == {}


def test_a_model_that_holds_itself_is_given_in_full_once():
    assert breakdown_pydantic_annotation(Tree) == {"name": str, "kids": [Tree]}

    class Forest(BaseModel):
        first: Tree
        second: Tree

    Forest.model_rebuild(_types_namespace={"Tree": Tree})
    assert breakdown_pydantic_annotation(Forest) == {
        "first": {"name": str, "kids": [Tree]},
        "second": Tree,
    }


def test_models_that_all_hold_each_other_are_given_in_a_line():
    """Each way through them would be given otherwise, and twelve of them have more than a billion."""
    names = [f"M{n}" for n in range(12)]
    made = {
        name: type(
            name,
            (BaseModel,),
            {"__annotations__": dict.fromkeys(names, "Any"), "__module__": __name__},
        )
        for name in names
    }
    for model in made.values():
        for name in names:
            model.model_fields[name].annotation = made[name]
    line = made
    for name in reversed(names[1:]):
        line = {**made, name: line}
    assert breakdown_pydantic_annotation(made["M0"]) == line


@pytest.mark.parametrize("form", [Named, Tree, Holder])
def test_an_instruction_shows_it(form):
    assert (
        "'name': <class 'str'>"
        in InstructionContent(instruction="go", response_format=form).rendered
    )


def test_it_goes_as_deep_as_it_is_let():
    assert breakdown_pydantic_annotation(Holder, max_depth=2)["many"] == [SIMPLE]
    for given in ({"max_depth": 1}, {"max_depth": 0}, {"max_depth": 2, "current_depth": 1}):
        with pytest.raises(RecursionError, match="Maximum recursion depth reached"):
            breakdown_pydantic_annotation(Holder, **given)


@pytest.mark.parametrize("given", [None, "text", {"key": "value"}, str, Simple(name="one")])
def test_what_is_no_model_is_refused(given):
    with pytest.raises(TypeError, match="must be a Pydantic model"):
        breakdown_pydantic_annotation(given)
