"""What a program written for lionagi 1.x sees of a Branch (ADR-0158 D2). Each test runs once with the 1.x class
and once with the new one, and says what both send."""

import asyncio

import pytest
from pydantic import BaseModel

from lionagi._errors import ExecutionError
from lionagi.conversation.branch import Branch
from lionagi.hooks.bus import HookBus, HookPoint
from lionagi.protocols.generic import Progression

from ._programs import IMAGE, OTHER, New, assistant, held, user


def heard(branch):
    """The points of a chat as a hook bus on the Branch is told them, in order."""
    told = []
    bus = HookBus()
    for point in (HookPoint.USER_PROMPT_SUBMIT, HookPoint.API_PRE_CALL, HookPoint.API_POST_CALL):

        async def handler(_point=point, **fields):
            told.append((_point, fields))

        bus.on(point, handler)
    branch._hooks = bus
    return told


async def test_a_chat_asks_and_adds_nothing(program):
    p = program("hello")
    assert await p.branch.chat("Hi") == "hello"
    assert p.sent == [[user("Instruction: Hi")]]
    assert held(p.branch) == []


async def test_a_recorded_chat_is_the_beginning_of_the_next(program):
    p = program("one", "two", system="You count.")
    assert await p.branch.chat_and_record("First") == "one"
    assert await p.branch.chat("Second") == "two"
    first = user("Guidance: You count.\nInstruction: First")
    assert p.sent == [[first], [first, assistant("one"), user("Instruction: Second")]]
    assert held(p.branch) == ["System", "Instruction", "AssistantResponse"]


async def test_a_progression_chooses_what_is_shown(program):
    p = program("one", "two", "three")
    await p.branch.chat_and_record("First")
    await p.branch.chat_and_record("Second")
    await p.branch.chat("Third", progression=list(p.branch.progression)[2:])
    assert p.sent[2] == [
        user("Instruction: Second"),
        assistant("two"),
        user("Instruction: Third"),
    ]


async def test_a_message_edited_or_removed_is_so_in_the_next_request(program):
    p = program("one", "two", "three")
    await p.branch.chat_and_record("First")
    await p.branch.chat_and_record("Second")
    first, answer, *_ = list(p.branch.messages)
    first.content = first.content.with_updates(instruction="Changed")
    p.branch.messages.exclude(answer)
    await p.branch.chat("Third")
    assert p.sent[2] == [
        user("Instruction: Changed"),
        assistant("two"),
        user("Instruction: Third"),
    ]


async def test_an_instruction_made_before_is_asked_as_it_is(program):
    p = program("a cat")
    asked = p.branch.msgs.create_instruction(instruction="Look", images=[IMAGE], image_detail="low")
    instruction, answer = await p.branch.chat(asked, return_ins_res_message=True)
    assert instruction.id == asked.id
    assert answer.response == "a cat"
    image = {"url": IMAGE, "detail": "low"}
    assert p.sent == [
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Instruction: Look"},
                    {"type": "image_url", "image_url": image},
                ],
            }
        ]
    ]


async def test_what_is_given_beside_an_instruction_goes_over_what_it_holds(program):
    p = program("ok", "ok")
    asked = p.branch.msgs.create_instruction(
        instruction="Look",
        images=[IMAGE],
        image_detail="low",
        tool_schemas=[{"function": {"name": "measure"}}],
    )
    await p.branch.chat(asked)
    await p.branch.chat(asked, images=[OTHER], guidance="Be brief.")
    (first,), (second,) = p.sent
    assert "measure" in first["content"][0]["text"]
    assert "measure" in second["content"][0]["text"]
    assert "Be brief." in second["content"][0]["text"]
    shown = [r["content"][1]["image_url"] for r in (first, second)]
    assert shown == [{"url": IMAGE, "detail": "low"}, {"url": OTHER, "detail": "auto"}]


class Shape(BaseModel):
    sides: int


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ({"guidance": "Be brief."}, "Be brief."),
        ({"context": [{"depth": 3}]}, "depth: 3"),
        ({"response_format": Shape}, "sides"),
        ({"request_fields": {"corners": "how many"}}, "corners"),
        ({"plain_content": "Just this."}, "Just this."),
        ({"tool_schemas": [{"function": {"name": "measure"}}]}, "measure"),
    ],
)
async def test_what_is_given_with_an_instruction_is_shown_with_it(program, given, shown):
    p = program("ok")
    instruction, _ = await p.branch.chat("Draw", **given, return_ins_res_message=True)
    assert p.sent == [[user(instruction.rendered)]]
    assert shown in instruction.rendered


async def test_the_two_messages_say_who_they_are_from_and_to(program):
    p = program("one", "two", "three")
    asked, answer = await p.branch.chat("Hi", return_ins_res_message=True)
    assert (asked.sender, asked.recipient) == ("user", p.branch.id)
    assert (answer.sender, answer.recipient) == (p.branch.id, "user")
    p.branch.user = "ann"
    asked, answer = await p.branch.chat("Hi", return_ins_res_message=True)
    assert (asked.sender, answer.recipient) == ("ann", "ann")
    asked, _ = await p.branch.chat("Hi", sender="bob", recipient="eve", return_ins_res_message=True)
    assert (asked.sender, asked.recipient) == ("bob", "eve")


async def test_a_failed_chat_adds_nothing_and_the_next_one_works(program):
    p = program(ValueError("the provider is down"), "hello")
    with pytest.raises(ExecutionError, match="the provider is down"):
        await p.branch.chat_and_record("Hi")
    assert held(p.branch) == []
    assert await p.branch.chat_and_record("Hi") == "hello"
    assert held(p.branch) == ["Instruction", "AssistantResponse"]


async def test_an_empty_answer_is_an_answer(program):
    p = program("")
    assert await p.branch.chat_and_record("Hi") == ""
    assert held(p.branch) == ["Instruction", "AssistantResponse"]


class Notes:
    def __init__(self, text):
        self.text = text

    async def provide(self, branch, instruction):
        return self.text


async def test_a_context_providers_block_is_shown_with_the_system_message(program):
    p = program("ok", "ok", system="You count.")
    p.branch.providers.register(Notes("The door is open."), name="door")
    await p.branch.chat_and_record("Hi")
    shown = "Guidance: |-\n  You count.\n\n  The door is {}.\nInstruction: Hi"
    assert p.sent == [[user(shown.format("open"))]]
    assert p.branch.last_context_report.blocks == ["The door is open."]
    assert [f["provider_name"] for f in p.branch.last_context_report.fired] == ["door"]
    # it is asked again for each chat, and nothing of it is in the messages
    p.branch.providers._entries[0].provider.text = "The door is shut."
    await p.branch.chat("And now?")
    assert p.sent[1][0] == user(shown.format("shut"))


async def test_context_providers_are_not_asked_without_a_system_message(program):
    p = program("ok")
    assert p.branch.last_context_report is None
    p.branch.providers.register(Notes("The door is open."), name="door")
    await p.branch.chat("Hi")
    assert p.sent == [[user("Instruction: Hi")]]
    assert p.branch.last_context_report.skipped == ["door"]


async def test_a_hook_bus_is_told_the_instruction_then_the_call_and_its_end(program):
    p = program("hello")
    told = heard(p.branch)
    await p.branch.chat_and_record("Hi")
    (first, submitted), (second, before), (third, after) = told
    assert (first, second, third) == (
        HookPoint.USER_PROMPT_SUBMIT,
        HookPoint.API_PRE_CALL,
        HookPoint.API_POST_CALL,
    )
    for fields in (submitted, before, after):
        assert fields["branch_id"] == fields["session_id"] == str(p.branch.id)
    assert (submitted["prompt"], submitted["permission_mode"]) == ("Instruction: Hi", "default")
    assert (after["status"], after["error"]) == ("completed", None)
    assert (before["model"], before["provider"]) == (after["model"], after["provider"])


async def test_a_hook_bus_is_told_that_the_call_failed(program):
    p = program(ValueError("the provider is down"))
    told = heard(p.branch)
    with pytest.raises(ExecutionError):
        await p.branch.chat("Hi")
    assert [point for point, _ in told][1:] == [HookPoint.API_PRE_CALL, HookPoint.API_POST_CALL]
    assert told[-1][1]["status"] == "failed"
    assert "the provider is down" not in str(told[-1][1])


async def test_a_request_that_cannot_be_made_still_ends_for_the_hook_bus(program):
    p = program("never")
    told = heard(p.branch)
    with pytest.raises(Exception) as raised:
        await p.branch.chat("Hi", progression=[p.branch.id])
    assert p.sent == []
    assert [point for point, _ in told][1:] == [HookPoint.API_PRE_CALL, HookPoint.API_POST_CALL]
    assert (told[-1][1]["status"], told[-1][1]["error"]) == ("error", type(raised.value).__name__)


async def test_a_call_that_was_not_reached_has_no_end_for_the_hook_bus(program):
    p = program("never", system="You count.")
    told = heard(p.branch)
    waits = asyncio.Event()

    class Waits:
        async def provide(self, branch, instruction):
            waits.set()
            await asyncio.Event().wait()

    p.branch.providers.register(Waits())
    chat = asyncio.create_task(p.branch.chat("Hi"))
    await asyncio.wait_for(waits.wait(), 5)
    chat.cancel()
    with pytest.raises(asyncio.CancelledError):
        await chat
    assert [point for point, _ in told] == [HookPoint.USER_PROMPT_SUBMIT]


async def test_the_hook_bus_is_told_the_session_a_branch_is_in(program):
    p = program("hello")
    told = heard(p.branch)
    p.branch._owning_session_id = "a session"
    await p.branch.chat("Hi")
    assert {fields["session_id"] for _, fields in told} == {"a session"}
    assert {fields["branch_id"] for _, fields in told} == {str(p.branch.id)}


async def test_a_view_curated_before_the_call_is_what_the_call_shows(program):
    p = program("one", "two", "three", "four")
    await p.branch.chat_and_record("First")
    await p.branch.chat_and_record("Second")
    bus = HookBus()

    async def fold(**_):
        view = Progression(order=list(p.branch.messages.progression)[2:])
        p.branch.metadata["current_progression"] = view

    bus.on(HookPoint.API_PRE_CALL, fold)
    p.branch._hooks = bus
    await p.branch.chat_and_record("Third")
    shown = [user("Instruction: Second"), assistant("two"), user("Instruction: Third")]
    assert p.sent[2] == shown
    # a message added later enters the view
    p.branch._hooks = None
    await p.branch.chat("Fourth")
    assert p.sent[3] == [*shown, assistant("three"), user("Instruction: Fourth")]


async def test_messages_are_announced_in_the_order_they_are_added(program):
    p = program("hello")
    added = []
    p.branch.msgs._on_message_added.append(lambda message: added.append(type(message).__name__))
    await p.branch.chat_and_record("Hi")
    assert added == ["Instruction", "AssistantResponse"]


def test_the_1x_system_prompt_goes_before_the_programs_own(program):
    from lionagi.session.prompts import LION_SYSTEM_MESSAGE

    p = program(system="You count.", use_lion_system_message=True)
    whole = f"{LION_SYSTEM_MESSAGE}\n\nDeveloper Prompt: You count.".strip()
    assert p.branch.system.content.system_message == whole


def test_the_two_template_arguments_are_taken_with_a_warning(program):
    for name in ("system_template", "system_template_context"):
        with pytest.warns(DeprecationWarning, match=f"^{name} is deprecated"):
            program(**{name: {"a": 1}})
