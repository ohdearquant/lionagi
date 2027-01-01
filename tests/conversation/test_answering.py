"""An answer in a form is one run of the model: the turns it has, the calls it makes in them, and what the program
gets when there is no answer (ADR-0163 D5, D6)."""

import json
import re

import pytest
from pydantic import BaseModel, SecretStr

from lionagi._errors import ExecutionError
from lionagi.backends import openrouter
from lionagi.conversation import Branch
from lionagi.conversation.model import iModel
from lionagi.operations.types import ExtractionError, SchemaRejectedError, UnparsedResponse
from lionagi.protocols.messages import ActionResponse, AssistantResponse

from ._programs import IMAGE, New, command, held, out, settle
from .test_run import Served
from .test_saved import SAVED
from .test_tools import add

PROSE, WRONG = "It comes to three.", '{"total": "three"}'


class Sum(BaseModel):
    """What it comes to."""

    total: int


THREE = out("sum", total=3)


def call(alias="a1"):
    return command(alias, "add", a=1)


async def operate(made, **given):
    given = {"instruction": "one", "response_format": Sum, "actions": True, **given}
    return await made.branch.operate(**given)


def outputs(branch):
    return [m.output for m in branch.messages if isinstance(m, ActionResponse)]


# --- its calls -----------------------------------------------------------------------------------


async def test_the_model_sees_what_a_tool_gave_and_then_answers():
    made = New(call(), THREE, tools=[add])
    got = await operate(made)
    assert isinstance(got, Sum) and got.total == 3 and got.action_required is True
    assert [(r.function, r.arguments) for r in got.action_requests] == [("add", {"a": 1})]
    assert [r.output for r in got.action_responses] == [3]
    first, second = made.sent
    assert "add" in first[0]["content"] and "OUT{sum: {field: value, ...}}" in first[0]["content"]
    assert "a1" in second[-1]["content"] and "3" in second[-1]["content"]
    assert held(made.branch) == [
        "Instruction",
        "AssistantResponse",
        "ActionRequest",
        "ActionResponse",
        "AssistantResponse",
    ]


async def test_a_later_request_has_the_answer_as_json_and_neither_the_form_nor_the_tools():
    made = New(THREE, "an answer", tools=[add])
    await operate(made)
    assert await made.branch.communicate("two") == "an answer"
    said = [m["content"] for m in made.sent[1]]
    assert '{"total":3}' in said and "OUT{" not in str(said) and "add" not in str(said)
    answer = next(m for m in made.branch.messages if isinstance(m, AssistantResponse))
    assert answer.metadata["original_text"] == THREE


@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_a_call_beside_the_answer_is_waited_for(strategy):
    ended = []

    async def slow(n: int) -> int:
        """Takes its time."""
        await settle()
        ended.append(n)
        return n

    answer = "\n".join([*(command(f"s{n}", "slow", n=n) for n in (1, 2)), THREE])
    got = await operate(New(answer, tools=[slow]), action_strategy=strategy)
    assert got.total == 3 and ended == [1, 2]
    assert [r.output for r in got.action_responses] == [1, 2]


async def test_a_call_written_as_a_field_is_not_made_and_the_model_is_told_how():
    asked = {"action_requests": [{"function": "add", "arguments": {"a": 1}}], "total": 0}
    made = New(json.dumps(asked), call(), THREE, tools=[add])
    got = await operate(made)
    assert got.total == 3 and outputs(made.branch) == [3]
    told = made.sent[1][-1]["content"]
    assert "no tool was called" in told and "<lact c1>name(argument=value)</lact>" in told


async def test_an_empty_list_of_calls_beside_an_answer_is_no_call():
    made = New('{"total": 3, "action_requests": [], "action_required": false}', tools=[add])
    got = await operate(made)
    assert (got.total, got.action_required, got.action_requests) == (3, False, [])


async def test_a_call_of_the_providers_own_is_made_too(monkeypatch):
    asked = {"name": "add", "arguments": '{"a": 1}'}
    served = Served(
        {"content": None, "tool_calls": [{"id": "1", "type": "function", "function": asked}]},
        {"content": '{"total": 3}'},
    )
    monkeypatch.setattr(openrouter._transport, "_open", served)
    model = iModel(model="openai/m", api_key="a.made.up.key", native_tools=True)
    branch = Branch(chat_model=model, tools=[add])
    got = await branch.operate(instruction="one", response_format=Sum, actions=True)
    assert got.total == 3 and [r.output for r in got.action_responses] == [3]
    assert [t["function"]["name"] for t in served.bodies[0]["tools"]] == ["add"]


async def test_without_a_form_the_turn_with_a_call_is_the_last():
    made = New(call(), tools=[add])
    got = await operate(made, response_format=None)
    assert [r.output for r in got.action_responses] == [3] and len(made.sent) == 1


@pytest.mark.parametrize("way", ["return_value", "return_none", "raise"])
@pytest.mark.parametrize("invoke", [True, False])
async def test_without_a_form_a_turn_without_a_call_is_returned_as_its_text(invoke, way):
    made = New(PROSE, tools=[add])
    given = {"response_format": None, "invoke_actions": invoke, "handle_validation": way}
    got = await operate(made, **given)
    assert type(got) is str and got == PROSE and len(made.sent) == 1


# --- its turns -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "said, told",
    [
        (PROSE, "your last turn gave no answer: write it as OUT{sum: {field: value, ...}}"),
        ("", "your last turn gave no answer"),
        (WRONG, "total"),
        (out("sum", total="three"), "total"),
    ],
)
async def test_a_turn_without_an_answer_that_fits_is_followed_by_another(said, told):
    made = New(said, THREE)
    got = await made.branch.operate(instruction="one", response_format=Sum)
    assert got == Sum(total=3) and told in made.sent[1][-1]["content"]


async def test_a_reason_that_was_asked_for_is_asked_for_again():
    made = New(THREE, out("sum", total=3, reason={"content": "one and two"}))
    got = await made.branch.operate(instruction="one", response_format=Sum, reason=True)
    assert (got.total, got.reason.content) == (3, "one and two")
    assert "reason" in made.sent[1][-1]["content"]


@pytest.mark.parametrize("last, error", [(PROSE, ExtractionError), (WRONG, SchemaRejectedError)])
async def test_there_are_five_turns_and_then_the_program_says_what_it_gets(last, error):
    ways = {"return_none": None, "return_value": last}
    for way, returned in ways.items():
        made = New(*[PROSE] * 4, last)
        assert await operate(made, handle_validation=way) == returned
        assert len(made.sent) == 5 and held(made.branch).count("AssistantResponse") == 5
    with pytest.raises(error, match="Sum") as e:
        await operate(New(*[PROSE] * 4, last), handle_validation="raise")
    assert type(e.value) is error


async def test_the_turns_that_call_tools_count_too():
    made = New(*(call(f"a{n}") for n in range(5)), tools=[add])
    got = await operate(made)
    assert isinstance(got, UnparsedResponse) and got.reason and outputs(made.branch) == [3] * 5


@pytest.mark.parametrize("retries, asked", [(0, 2), (1, 3), (3, 5)])
async def test_communicate_asks_again_as_often_as_it_is_told(retries, asked):
    made = New(*[PROSE] * asked)
    with pytest.raises(ValueError):
        await made.branch.communicate("one", response_format=Sum, num_parse_retries=retries)
    assert len(made.sent) == asked


async def test_a_model_given_to_parse_with_is_asked_in_place_of_a_second_turn():
    made, other = New(call(), PROSE, tools=[add]), New('{"total": 3}')
    got = await operate(made, parse_model=other)
    assert got.total == 3 and [r.output for r in got.action_responses] == [3]
    assert len(made.sent) == 2 and len(other.sent) == 1
    assert PROSE in str(other.sent) and "one" not in [m["content"] for m in other.sent[0]]
    last = made.branch.messages[-1]
    assert (last.response, last.metadata["original_text"]) == ('{"total":3}', PROSE)


async def test_a_model_given_to_parse_with_is_asked_when_a_reason_is_wanted_too():
    made, other = New(PROSE), New('{"total": 3, "reason": {"content": "one and two"}}')
    asked = {"instruction": "one", "response_format": Sum, "reason": True}
    got = await made.branch.operate(**asked, parse_model=other)
    assert (got.total, got.reason.content) == (3, "one and two")
    assert len(made.sent) == len(other.sent) == 1


@pytest.mark.parametrize("more", [{"reason": True}, {"actions": True}])
async def test_operate_asks_its_own_model_again_and_not_the_parse_model_of_the_branch(more):
    fits = out("sum", total=3, reason={"content": "one and two"})
    made, other = New(PROSE, fits, tools=[add]), New()
    made.branch.parse_model = other
    got = await made.branch.operate(instruction="one", response_format=Sum, **more)
    assert got.total == 3 and len(made.sent) == 2 and other.sent == []


async def test_a_dict_as_the_form_keeps_what_the_program_says_of_an_answer_that_does_not_fit():
    ways = {"instruction": "one", "response_format": {"total": "the sum"}}
    assert await New(*[PROSE] * 5).branch.operate(**ways, handle_validation="return_none") is None
    with pytest.raises(ExtractionError):
        await New(*[PROSE] * 5).branch.operate(**ways, handle_validation="raise")


async def test_operate_takes_an_instruction_that_is_not_a_text():
    made = New("an answer")
    assert await made.branch.operate(instruction={"who": "Tom"}) == "an answer"
    assert "Tom" in str(made.sent)


async def test_parse_takes_an_instance_for_its_class():
    assert await New().branch.parse('{"total": 3}', response_format=Sum(total=1)) == Sum(total=3)


async def test_communicate_leaves_the_settings_it_is_given_as_they_are():
    settings = {"similarity_threshold": 0.9, "handle_validation": "return_none"}
    given = dict(settings)
    made = New(*[PROSE] * 5).branch
    assert await made.communicate("one", response_format=Sum, fuzzy_match_kwargs=given) is None
    assert given == settings


async def test_an_error_of_a_later_turn_is_raised_and_what_was_said_stays():
    made = New(call(), RuntimeError("down"), tools=[add])
    with pytest.raises(ExecutionError, match="down"):
        await operate(made)
    assert held(made.branch) == [
        "Instruction",
        "AssistantResponse",
        "ActionRequest",
        "ActionResponse",
    ]


# --- what it is given ----------------------------------------------------------------------------


async def test_the_request_is_made_of_what_the_program_gave():
    made = New("first", THREE)
    await made.branch.communicate("zero")
    given = {"images": [IMAGE], "image_detail": "low", "sender": "ann", "recipient": "bob"}
    schemas = [{"type": "function", "function": {"name": "measure", "parameters": {}}}]
    await operate(made, actions=False, progression=[], tool_schemas=schemas, **given)
    said = str(made.sent[1])
    assert "zero" not in said and "measure" in said
    (parts,) = [m["content"] for m in made.sent[1] if isinstance(m["content"], list)]
    assert {"type": "image_url", "image_url": {"url": IMAGE, "detail": "low"}} in parts
    asked = made.branch.messages[2]
    assert (asked.sender, asked.recipient) == ("ann", "bob")


async def test_the_messages_may_be_cleared_first():
    made = New("first", THREE)
    await made.branch.communicate("zero")
    await operate(made, clear_messages=True)
    assert "zero" not in str(made.sent[1])
    assert held(made.branch) == ["Instruction", "AssistantResponse"]


# --- what it is shown ----------------------------------------------------------------------------


async def test_a_model_with_no_tools_is_not_told_how_to_call_one():
    made = New(THREE, tools=[add])
    await operate(made, actions=False)
    system = made.sent[0][0]["content"]
    assert "OUT{sum:" in system and not re.search("<lact|COMMANDS|add", system)


@pytest.mark.parametrize("tools", [[], (), False])
async def test_an_empty_list_of_tools_offers_none_and_none_is_called(tools):
    made = New(call(), THREE, tools=[add])
    got = await operate(made, tools=tools)
    assert "add" not in made.sent[0][0]["content"]
    assert got.total == 3 and 3 not in outputs(made.branch)


async def test_the_default_of_a_secret_is_shown_masked():
    class Login(BaseModel):
        name: str
        word: SecretStr = SecretStr("open sesame")

    made = New('{"name": "a"}')
    got = await made.branch.operate(instruction="one", response_format=Login)
    assert got.word.get_secret_value() == "open sesame"
    assert "sesame" not in str(made.sent) and "*****" in str(made.sent)
    assert "sesame" not in str(made.branch.to_dict(mode="json"))


@pytest.mark.parametrize("form", SAVED["branches"])
async def test_a_branch_saved_by_1x_goes_on(form):
    made = New(call(), THREE)
    branch = Branch.from_dict(SAVED["branches"][form], chat_model=made)
    branch.register_tools(add)
    before = [m.id for m in branch.messages]
    got = await branch.operate(
        instruction="one", response_format=Sum, actions=True, progression=before
    )
    assert got.total == 3 and [r.output for r in got.action_responses] == [3]
    assert len(branch.messages) == len(before) + 5
