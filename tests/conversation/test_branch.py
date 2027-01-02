"""What a program sees of a Branch, and what its model is sent (ADR-0158 D2)."""

import asyncio

import pytest
from pydantic import BaseModel

from lionagi._errors import ExecutionError
from lionagi.conversation._messages import _instruction_of

from ._programs import IMAGE, OTHER, New, assistant, command, held, retrieved, user


async def test_a_chat_asks_and_adds_nothing():
    p = New("hello")
    assert await p.branch.chat("Hi") == "hello"
    assert p.sent == [[user("Instruction: Hi")]]
    assert held(p.branch) == []


async def test_a_recorded_chat_is_the_beginning_of_the_next():
    p = New("one", "two", system="You count.")
    assert await p.branch.chat_and_record("First") == "one"
    assert await p.branch.chat("Second") == "two"
    first = [{"role": "system", "content": "You count."}, user("Instruction: First")]
    assert p.sent == [first, [*first, assistant("one"), user("Instruction: Second")]]
    assert held(p.branch) == ["System", "Instruction", "AssistantResponse"]


async def test_a_progression_chooses_what_is_shown():
    p = New("one", "two", "three")
    await p.branch.chat_and_record("First")
    await p.branch.chat_and_record("Second")
    await p.branch.chat("Third", progression=list(p.branch.progression)[2:])
    assert p.sent[2] == [
        user("Instruction: Second"),
        assistant("two"),
        user("Instruction: Third"),
    ]


async def test_a_message_edited_or_removed_is_so_in_the_next_request():
    p = New("one", "two", "three")
    await p.branch.chat_and_record("First")
    await p.branch.chat_and_record("Second")
    first, answer, *_ = list(p.branch.messages)
    first.content = first.content.with_updates(instruction="Changed")
    p.branch.msgs.remove(answer)
    await p.branch.chat("Third")
    assert p.sent[2] == [
        user("Instruction: Changed"),
        user("Instruction: Second"),
        assistant("two"),
        user("Instruction: Third"),
    ]


async def test_an_instruction_made_before_is_asked_as_it_is():
    p = New("a cat")
    asked = _instruction_of(instruction="Look", images=[IMAGE], image_detail="low")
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


async def test_what_is_given_beside_an_instruction_goes_over_what_it_holds():
    p = New("ok", "ok")
    asked = _instruction_of(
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
async def test_what_is_given_with_an_instruction_is_shown_with_it(given, shown):
    p = New("ok")
    instruction, _ = await p.branch.chat("Draw", **given, return_ins_res_message=True)
    assert p.sent == [[user(instruction.rendered)]]
    assert shown in instruction.rendered


async def test_the_two_messages_say_who_they_are_from_and_to():
    p = New("one", "two", "three")
    asked, answer = await p.branch.chat("Hi", return_ins_res_message=True)
    assert (asked.sender, asked.recipient) == ("user", p.branch.id)
    assert (answer.sender, answer.recipient) == (p.branch.id, "user")
    p.branch.user = "ann"
    asked, answer = await p.branch.chat("Hi", return_ins_res_message=True)
    assert (asked.sender, answer.recipient) == ("ann", "ann")
    asked, _ = await p.branch.chat("Hi", sender="bob", recipient="eve", return_ins_res_message=True)
    assert (asked.sender, asked.recipient) == ("bob", "eve")


async def test_a_failed_chat_adds_nothing_and_the_next_one_works():
    p = New(ValueError("the provider is down"), "hello")
    with pytest.raises(ExecutionError, match="the provider is down"):
        await p.branch.chat_and_record("Hi")
    assert held(p.branch) == []
    assert await p.branch.chat_and_record("Hi") == "hello"
    assert held(p.branch) == ["Instruction", "AssistantResponse"]


async def test_an_empty_answer_is_an_answer():
    p = New("")
    assert await p.branch.chat_and_record("Hi") == ""
    assert held(p.branch) == ["Instruction", "AssistantResponse"]


class Notes:
    def __init__(self, text):
        self.text = text

    async def provide(self, branch, instruction):
        return self.text


async def test_a_run_with_tools_is_shown_what_was_retrieved_as_a_chat_is():
    def look() -> str:
        """Looks."""
        return "a cat"

    p = New("I see.", tools=[look])
    p.branch.providers.register(Notes("The door is open."), name="door")
    p.branch.providers.register(Notes("It rains."), name="weather")
    async for _ in p.branch.run("Hi", tools=True):
        pass
    door, rain = ("door", "The door is open."), ("weather", "It rains.")
    said = retrieved((*door, "7f6ceb55b490f4bb"), (*rain, "6f58a7623963538d"))["content"]
    assert p.sent[0][1:3] == [user(f"[_in0] {said}"), user("[_in1] Instruction: Hi")]


async def test_a_context_providers_block_is_shown_before_the_instruction_and_not_kept():
    p = New("ok", "ok")
    assert p.branch.last_context_report is None
    p.branch.providers.register(Notes("The door is open."), name="door")
    await p.branch.chat_and_record("Hi")
    assert p.sent == [
        [retrieved(("door", "The door is open.", "7f6ceb55b490f4bb")), user("Instruction: Hi")]
    ]
    assert p.branch.last_context_report.blocks == ["The door is open."]
    assert [f["provider_name"] for f in p.branch.last_context_report.fired] == ["door"]
    # it is asked again for each chat, and nothing of it is in the messages
    p.branch.providers._entries[0].provider.text = "The door is shut."
    await p.branch.chat("And now?")
    assert p.sent[1] == [
        user("Instruction: Hi"),
        assistant("ok"),
        retrieved(("door", "The door is shut.", "a4649aa06ad4e22d")),
        user("Instruction: And now?"),
    ]


async def test_a_provider_is_asked_once_for_all_the_turns_of_a_run():
    asked = []

    class Counts:
        async def provide(self, branch, instruction):
            asked.append(instruction.content.instruction)
            return f"note {len(asked)}"

    def add(a: int, b: int) -> int:
        """Adds."""
        return a + b

    p = New(command("a1", "add", a=1, b=2), "three", "bye", tools=[add])
    p.branch.providers.register(Counts())
    async for _ in p.branch.run("Add", tools=True):
        pass
    await p.branch.chat("Bye")
    assert asked == ["Add", "Bye"]
    assert [[n for n in (1, 2) if f"note {n}" in str(sent)] for sent in p.sent] == [[1], [1], [2]]


async def test_a_request_that_cannot_be_made_is_told_to_have_ended():
    p = New("never")
    with pytest.raises(Exception) as raised:
        await p.branch.chat("Hi", progression=[p.branch.id])
    assert p.sent == []
    asked, ended = p.branch.actor.bus.events("model.")
    assert (asked.kind, ended.kind) == ("model.asked", "model.answered")
    assert (ended.payload["status"], ended.payload["error"]) == (
        "error",
        type(raised.value).__name__,
    )


async def test_a_call_that_was_not_reached_is_not_told():
    p = New("never", system="You count.")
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
    assert p.branch.actor.bus.events("model.") == []


async def test_a_view_curated_before_the_call_is_what_the_call_shows():
    p = New("one", "two", "three", "four")
    await p.branch.chat_and_record("First")
    await p.branch.chat_and_record("Second")
    view = list(p.branch.msgs.progression)[2:]
    p.branch.metadata["current_progression"] = view
    await p.branch.chat_and_record("Third")
    shown = [user("Instruction: Second"), assistant("two"), user("Instruction: Third")]
    assert p.sent[2] == shown
    # a message added later enters the view
    await p.branch.chat("Fourth")
    assert p.sent[3] == [*shown, assistant("three"), user("Instruction: Fourth")]


async def test_messages_are_announced_in_the_order_they_are_added():
    p = New("hello")
    added = []
    p.branch.msgs._added.append(lambda message: added.append(type(message).__name__))
    await p.branch.chat_and_record("Hi")
    assert added == ["Instruction", "AssistantResponse"]


@pytest.mark.parametrize(
    "left", ["use_lion_system_message", "log_config", "logs", "system_template"]
)
def test_an_argument_that_left_is_refused_by_its_name(left):
    with pytest.raises(ValueError, match=left):
        New(**{left: True})
