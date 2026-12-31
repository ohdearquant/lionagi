# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The class an answer is read into: the form a program names, and the fields asked for beside it."""

import asyncio
import gc
import json
import subprocess
import sys
import weakref

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    ValidationInfo,
    computed_field,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

from lionagi.ln import BoundedLRUCache
from lionagi.operations import _answer
from lionagi.operations._answer import declared, filled, request_class, response_class
from lionagi.operations.schema import JsonStructure
from lionagi.runtime.actor import Operable

from ._programs import New


class Report(BaseModel):
    value: int = 10


class WithResults(Report):
    action_responses: int = 7


class Mood(BaseModel):
    mood: str = Field(description="one word")
    sure: float = Field(0.5, ge=0, le=1)

    @field_validator("mood")
    @classmethod
    def quiet(cls, value):
        if value.endswith("!"):
            raise ValueError("loud")
        return value.lower()


class Kept(BaseModel):
    model_config = ConfigDict(extra="allow")
    said: str
    sure: float = 0.5
    marks: list[int] = Field(default_factory=list)
    _seen: int = PrivateAttr(default=3)


class KeptWithResults(Kept):
    results: list[int] = Field(default_factory=list)


def test_a_filled_answer_holds_all_that_pydantic_keeps_in_an_instance():
    """`filled` writes the four places in which pydantic keeps an instance, so that nothing is validated twice.
    Read on pydantic 2.13.3. When this fails after an upgrade, `filled` has to be changed with it."""
    places = (
        "__dict__",
        "__pydantic_fields_set__",
        "__pydantic_extra__",
        "__pydantic_private__",
    )
    assert BaseModel.__slots__ == places
    said = {"said": "yes", "beside": 1}
    made = Kept.model_validate(said)
    made._seen = 4
    one = filled(KeptWithResults, made, results=[7])
    asked = KeptWithResults.model_validate({**said, "results": [7]})
    asked._seen = 4
    for place in places:
        assert getattr(one, place) == getattr(asked, place), place
    assert one == asked and repr(one) == repr(asked)
    assert one.model_dump() == asked.model_dump()
    assert one.model_dump(exclude_unset=True) == {**said, "results": [7]}
    copied = one.model_copy(update={"sure": 1.0})
    assert (copied.sure, copied._seen, copied.beside) == (1.0, 4, 1)

    # a key the first class had no field for, and the second has
    made = Kept.model_validate({**said, "results": "what the model wrote"})
    one = filled(KeptWithResults, made, results=[7])
    assert one.results == [7] and one.model_extra == {"beside": 1}


@pytest.mark.parametrize("base", [Report, WithResults])
@pytest.mark.parametrize("route", ["operate", "structure"])
def test_the_results_are_not_asked_of_the_model(route, base):
    if route == "operate":
        request = request_class("Boundary", base, actions=True)
        response = response_class("Boundary", request, actions=True)
    else:
        structure = JsonStructure(base, actions=True, name="Boundary")
        request, response = structure.request_schema(), structure.response_schema()

    assert (request.__name__, response.__name__) == ("BoundaryRequest", "BoundaryResponse")
    assert issubclass(request, base) and issubclass(response, request)
    assert ("action_responses" in request.model_fields) is (base is WithResults)
    assert response().action_responses == (7 if base is WithResults else None)
    assert response().value == 10


def test_the_model_reads_of_an_added_field_what_it_read_of_a_spec():
    """The text 1.x sent for `Spec(str, name="mood", description="one word")` and
    `Spec(float, name="sure", default=0.5, ge=0, le=1)`."""
    asked = request_class("Report", Report, added=(Mood,)).model_json_schema()
    assert asked["properties"] == {
        "mood": {"description": "one word", "name": "mood", "title": "Mood", "type": "string"},
        "sure": {
            "default": 0.5,
            "maximum": 1,
            "minimum": 0,
            "name": "sure",
            "title": "Sure",
            "type": "number",
        },
        "value": {"default": 10, "title": "Value", "type": "integer"},
    }
    assert asked["required"] == ["mood"]


def test_each_kind_of_field_validator_runs_in_the_order_of_the_class():
    class Ordered(BaseModel):
        taken: str
        other: str = ""

        @field_validator("taken", mode="before")
        @classmethod
        def text(cls, value):
            return str(value)

        @field_validator("*")
        @classmethod
        def all_of_them(cls, value):
            return value + "a"

        @field_validator("taken")
        @classmethod
        def named(cls, value, info: ValidationInfo):
            return f"{value}-{info.field_name}"

        @field_validator("taken", mode="wrap")
        @classmethod
        def around(cls, value, handler):
            return f"({handler(value)})"

    class Whole(BaseModel):
        whole: int

        @field_validator("whole", mode="plain")
        @classmethod
        def read(cls, value):
            return len(value)

    made = request_class("Report", None, added=(Ordered, Whole))
    assert made(taken=1, whole="abc").model_dump() == {
        **Ordered(taken=1).model_dump(),
        **Whole(whole="abc").model_dump(),
    }
    assert made(taken=1, whole="abc").taken == "(1a-taken)"


def test_of_two_classes_with_one_field_the_later_says_what_it_is():
    class First(BaseModel):
        value: int = 1
        label: str = "kept"

    class Last(BaseModel):
        value: int = 2

    assert request_class("Two", None, added=(First, Last))().model_dump() == {
        "value": 2,
        "label": "kept",
    }


def test_the_settings_of_the_answer_are_those_of_the_form():
    class Strict(BaseModel):
        model_config = ConfigDict(extra="forbid", title="Not this")
        mood: str

    class Loose(BaseModel):
        model_config = ConfigDict(extra="allow")
        value: int

    made = request_class("Loose", Loose, added=(Strict,))
    assert made(value=1, mood="calm", more=2).more == 2
    assert made.model_json_schema()["title"] == "LooseRequest"


def test_what_a_model_writes_for_its_calls_is_read_as_before():
    made = response_class("R", request_class("R", None, reason=True, actions=True), actions=True)
    call = {"function": "add", "arguments": {"a": 1}}
    got = made(action_required=None, action_requests=[call, call], action_responses=None)
    assert got.reason is None and got.action_required is False and got.action_responses == []
    assert [one.model_dump() for one in got.action_requests] == [call]
    assert made(action_required="yes").action_required is True


# --- one class for one form ------------------------------------------------------------------------


def test_the_same_form_and_fields_give_the_same_class():
    assert request_class("Report", Report, added=(Mood,)) is request_class(
        "Report", Report, added=(Mood,)
    )
    twin = type("Report", (BaseModel,), {"__annotations__": {"value": int}})
    assert request_class("Report", twin) is not request_class("Report", Report)
    assert request_class("Report", Report, reason=True) is not request_class("Report", Report)
    first, second = (JsonStructure(Report, actions=True, name="Same") for _ in range(2))
    assert first.request_schema() is second.request_schema()


def test_a_size_of_zero_makes_a_new_class_each_time(monkeypatch):
    monkeypatch.setenv("LIONAGI_OPERATIVE_MODEL_CACHE_SIZE", "0")
    name = "LIONAGI_OPERATIVE_MODEL_CACHE_SIZE"
    monkeypatch.setattr(_answer, "_classes", BoundedLRUCache(name, 512, weak_values=True))
    assert request_class("Report", Report) is not request_class("Report", Report)


def test_a_class_leaves_with_its_last_user():
    held = weakref.ref(request_class("OnlyHere", Report, added=(Mood,)))
    gc.collect()
    assert held() is None


# --- what field_models refuses ---------------------------------------------------------------------


class Checked(BaseModel):
    low: int

    @model_validator(mode="after")
    def check(self):
        return self


class Written(BaseModel):
    low: int

    @field_serializer("low")
    def write(self, value):
        return str(value)


class WrittenWhole(BaseModel):
    low: int

    @model_serializer
    def write(self):
        return {}


class Computed(BaseModel):
    low: int

    @computed_field
    def high(self) -> int:
        return self.low + 1


@pytest.mark.parametrize(
    "wrong, why",
    [
        ([object()], "takes pydantic classes"),
        ([Mood(mood="calm")], "takes pydantic classes"),
        ([str], "takes pydantic classes"),
        ([Checked], "Checked in field_models has a model_validator"),
        ([Written], "Written in field_models has a field_serializer"),
        ([WrittenWhole], "WrittenWhole in field_models has a model_serializer"),
        ([Mood, Computed], "Computed in field_models has a computed_field"),
    ],
)
async def test_what_cannot_be_added_is_refused_before_a_model_is_asked(wrong, why):
    made = New("an answer")
    with pytest.raises(TypeError, match=why):
        await made.branch.operate(instruction="one", field_models=wrong)
    assert made.sent == []


def test_one_class_may_stand_without_a_list():
    assert declared(Mood) == (Mood,)
    assert declared(None) == declared([]) == ()


# --- in an operation -------------------------------------------------------------------------------


async def test_an_added_class_checks_what_the_model_wrote():
    wrong, right = ({"value": 1, "mood": mood} for mood in ("Calm!", "Calm"))
    made = New(json.dumps(wrong), json.dumps(right))
    got = await made.branch.operate(instruction="one", response_format=Report, field_models=[Mood])
    assert isinstance(got, Report)
    assert got.model_dump() == {"value": 1, "mood": "calm", "sure": 0.5}
    assert len(made.sent) == 2 and "loud" in json.dumps(made.sent[1])


async def test_a_field_the_form_has_too_stays_as_it_is_there():
    class Own(BaseModel):
        mood: str = "mine"

    made = New('{"sure": 1}', '{"mood": "Calm!"}')
    for mood in ("mine", "Calm!"):
        got = await made.branch.operate(instruction="one", response_format=Own, field_models=[Mood])
        assert got.mood == mood
    assert len(made.sent) == 2


async def test_the_operable_of_the_runtime_is_no_form():
    made = New("an answer")
    branch = made.branch
    for asked in (branch.operate, branch.communicate, branch.chat, branch.ReAct):
        with pytest.raises(TypeError, match="Operable"):
            await asked(instruction="one", response_format=Operable())
    with pytest.raises(TypeError, match="Operable"):
        await branch.parse("{}", response_format=Operable())
    assert made.sent == []


def test_the_pair_of_1x_is_gone():
    for module in ("lionagi", "lionagi.ln", "lionagi.ln.types"):
        for name in ("Spec", "Operable", "CommonMeta"):
            done = subprocess.run(
                [sys.executable, "-c", f"from {module} import {name}"],
                capture_output=True,
                text=True,
            )
            assert done.returncode == 1 and f"cannot import name '{name}'" in done.stderr
