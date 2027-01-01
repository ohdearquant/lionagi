# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The values of the package that can be changed: none has a hash, and each comes back from its JSON."""

from __future__ import annotations

import pkgutil
from dataclasses import dataclass, field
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


@dataclass(slots=True, eq=False)
class MutableContext(DataClass):
    values: list[int] = field(default_factory=list)


# The fieldless DataClass base is checked directly for container admission. Its
# supported mutation contract is exercised through a declared-field subclass.
MUTATION_CASES = [
    (DataClass, DataClass, None, None, None),
    (MessageContent, MessageContent, "_revision", 0, 1),
    (AssistantResponseContent, AssistantResponseContent, "assistant_response", "", "changed"),
    (ActionRequestContent, ActionRequestContent, "function", "", "changed"),
    (ActionResponseContent, ActionResponseContent, "output", None, "changed"),
    (InstructionContent, InstructionContent, "instruction", None, "changed"),
    (SystemContent, SystemContent, "system_message", "before", "after"),
    (FunctionSchema, lambda: FunctionSchema(name="before"), "name", "before", "after"),
    (fields.Instruct, fields.Instruct, "instruction", None, "changed"),
    (fields.Reason, fields.Reason, "title", None, "changed"),
    (fields.ActionRequestModel, fields.ActionRequestModel, "function", None, "changed"),
    (fields.ActionResponseModel, fields.ActionResponseModel, "output", None, "changed"),
    (ReActAnalysis, ReActAnalysis, "analysis", "", "changed"),
    (Analysis, Analysis, "answer", None, "changed"),
]


def _family(root):
    for child in root.__subclasses__():
        yield child
        yield from _family(child)


def test_every_mutable_dataclass_of_the_package_is_unhashable_and_has_a_case():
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
    assert [c for c in mutable if c.__hash__ is not None] == []
    assert mutable | {DataClass} == {
        case[0] for case in MUTATION_CASES if issubclass(case[0], DataClass)
    }


def _reject_container_admission(value):
    for admit in (hash, lambda item: {item}, lambda item: {item: "value"}):
        with pytest.raises(TypeError, match="unhashable type"):
            admit(value)


@pytest.mark.parametrize(
    ("model_type", "factory", "attribute", "before", "after"),
    MUTATION_CASES,
    ids=[f"{entry[0].__module__}.{entry[0].__qualname__}" for entry in MUTATION_CASES],
)
def test_mutable_family_refuses_container_admission_and_remains_mutable(
    model_type, factory, attribute, before, after
):
    instance = factory()
    assert model_type.__hash__ is None
    _reject_container_admission(instance)

    if model_type is DataClass:
        instance = MutableContext([1])
        instance.values.append(2)
        assert instance.values == [1, 2]
    else:
        setattr(instance, attribute, before)
        assert getattr(instance, attribute) == before
        setattr(instance, attribute, after)
        assert getattr(instance, attribute) == after
    _reject_container_admission(instance)


@pytest.mark.parametrize(
    ("model_type", "factory"),
    [(entry[0], entry[1]) for entry in MUTATION_CASES],
    ids=[f"{entry[0].__module__}.{entry[0].__qualname__}" for entry in MUTATION_CASES],
)
def test_mutable_family_serialization_roundtrips(model_type, factory):
    instance = factory()
    if isinstance(instance, DataClass):
        payload = instance.to_dict(mode="json")
        restored = model_type(**payload)
        assert restored.to_dict() == payload
    else:
        restored = model_type.model_validate_json(instance.model_dump_json())
        assert restored.model_dump() == instance.model_dump()
    assert restored is not instance
    assert restored == instance


def test_mutable_dataclass_equality_and_updates_preserve_exact_type():
    @dataclass(slots=True, eq=False)
    class OtherContext(DataClass):
        values: list[int]

    first = MutableContext([1])
    equal = MutableContext([1])
    assert first == equal
    assert first != OtherContext([1])
    equal.values.append(2)
    assert first != equal
    updated = first.with_updates(values=[3])
    assert updated.to_dict() == {"values": [3]}
    assert first.to_dict() == {"values": [1]}


def test_message_generated_equality_remains_in_force():
    first = ActionResponseContent(output=[1])
    equal = ActionResponseContent(output=[1])
    equal._revision = first._revision + 1
    assert first == equal  # The revision field declares compare=False.
    assert ActionResponseContent.__eq__ is not DataClass.__eq__
    equal.output.append(2)
    assert first != equal


@pytest.mark.parametrize(
    "value",
    [
        fields.Instruct(instruction="work"),
        fields.Reason(title="reason"),
        fields.ActionRequestModel(function="f", arguments={"n": 1}),
        fields.ActionResponseModel(function="f", output={"n": 1}),
        ReActAnalysis(analysis="continue", extension_needed=True),
        Analysis(answer="done"),
    ],
)
def test_mutable_dto_roundtrips(value):
    restored = type(value).model_validate_json(value.model_dump_json())
    assert restored == value
    assert restored is not value


def test_function_schema_shape_and_mutation_remain_available():
    schema = FunctionSchema(name="f", parameters={"type": "object"})
    assert schema.to_dict() == {
        "type": "function",
        "function": {
            "name": "f",
            "description": None,
            "parameters": {"type": "object"},
            "strict": None,
        },
    }
    schema.name = "updated"
    assert schema.to_dict()["function"]["name"] == "updated"
