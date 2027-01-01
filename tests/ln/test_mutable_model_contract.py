# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The values of the package that can be changed: none has a hash, and each comes back from its JSON."""

import pkgutil
from dataclasses import dataclass
from importlib import import_module

import pytest

import lionagi
from lionagi.libs.schema.function_to_schema import FunctionSchema
from lionagi.ln.types import DataClass
from lionagi.operations import fields
from lionagi.operations.react import Analysis, ReActAnalysis
from lionagi.protocols.messages.action_request import ActionRequestContent
from lionagi.protocols.messages.action_response import ActionResponseContent
from lionagi.protocols.messages.assistant_response import AssistantResponseContent
from lionagi.protocols.messages.instruction import InstructionContent
from lionagi.protocols.messages.message import MessageContent
from lionagi.protocols.messages.system import SystemContent

DATACLASSES = [
    DataClass(),
    MessageContent(),
    AssistantResponseContent(assistant_response="a"),
    ActionRequestContent(function="f", arguments={"n": 1}),
    ActionResponseContent(function="f", output={"n": 1}),
    InstructionContent(instruction="work"),
    SystemContent(system_message="s"),
]
MODELS = [
    FunctionSchema(name="f", parameters={"type": "object"}),
    fields.Instruct(instruction="work"),
    fields.Reason(title="reason"),
    fields.ActionRequestModel(function="f", arguments={"n": 1}),
    fields.ActionResponseModel(function="f", output={"n": 1}),
    ReActAnalysis(analysis="continue", extension_needed=True),
    Analysis(answer="done"),
]


def _family(root):
    for child in root.__subclasses__():
        yield child
        yield from _family(child)


def test_every_mutable_dataclass_of_the_package_is_listed_here():
    for module in pkgutil.walk_packages(lionagi.__path__, "lionagi."):
        if module.name.rpartition(".")[2] == "__main__":
            continue
        try:
            import_module(module.name)
        except ModuleNotFoundError as error:
            # An optional package that is not installed; a module of ours is never missing.
            assert not error.name.startswith("lionagi"), module.name

    ours = {c for c in _family(DataClass) if c.__module__.startswith("lionagi.")}
    mutable = {c for c in ours if not c.__dataclass_params__.frozen}
    assert mutable | {DataClass} == {type(value) for value in DATACLASSES}


@pytest.mark.parametrize("value", [*DATACLASSES, *MODELS], ids=lambda value: type(value).__name__)
def test_it_has_no_hash_and_comes_back_from_its_json(value):
    with pytest.raises(TypeError, match="unhashable type"):
        hash(value)
    if isinstance(value, DataClass):
        restored = type(value)(**value.to_dict(mode="json"))
    else:
        restored = type(value).model_validate_json(value.model_dump_json())
    assert restored == value and restored is not value


@dataclass(slots=True, eq=False)
class Held(DataClass):
    values: list[int]


@dataclass(slots=True, eq=False)
class Other(DataClass):
    values: list[int]


@pytest.mark.parametrize(("made", "held"), [(Held, "values"), (ActionResponseContent, "output")])
def test_two_are_equal_while_they_hold_the_same(made, held):
    first, second = made(**{held: [1]}), made(**{held: [1]})
    assert first == second and first != Other([1])
    getattr(second, held).append(2)
    assert first != second


def test_an_updated_copy_leaves_the_first_as_it_was():
    first = Held([1])
    assert first.with_updates(values=[3]).to_dict() == {"values": [3]}
    assert first.to_dict() == {"values": [1]}
