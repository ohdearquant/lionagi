"""`Branch.run(parts=True)`: an answer given as it is written, and its message after it (ADR-0159 D12)."""

import asyncio

import pytest
from hypothesis import given
from hypothesis import strategies as st

from lionagi.conversation import AnswerPart, Branch, LoopBreak
from lionagi.conversation.message import AssistantResponse, RoledMessage
from lionagi.runtime import lndl
from lionagi.runtime.parts import Parts
from lionagi.testing import StreamResponse, TextResponse, scripted_imodel

from ._programs import Kept, New, held


class Writes:
    """A backend that gives each answer piece by piece. An `int` in one begins the attempt of that number, and
    an `Event` is waited for."""

    parts = True

    def __init__(self, *answers):
        self.answers, self.given, self.cut = list(answers), [], 0

    async def __call__(self, view, *, on_part=None):
        attempt, said = 1, []
        try:
            for piece in self.answers.pop(0):
                if isinstance(piece, int):
                    attempt, said = piece, []
                elif isinstance(piece, asyncio.Event):
                    await piece.wait()
                else:
                    said.append(piece)
                    if on_part is not None:
                        self.given.append(piece)
                        on_part(AnswerPart(piece, attempt))
                    await asyncio.sleep(0)
        except asyncio.CancelledError:
            self.cut += 1
            raise
        return "".join(said)


def add(a: int, b: int = 2) -> int:
    """Adds two numbers."""
    return a + b


CALL = ["I add ", "them.\n<la", "ct a1>add(a=1, ", "b=4)</lact>", " Then I say it."]
LAST = ["It ", "is ", "5."]


async def all_of(run):
    return [item async for item in run]


def texts(items):
    return [i.text if isinstance(i, AnswerPart) else type(i).__name__ for i in items]


@pytest.mark.parametrize("tools", [None, True])
async def test_an_answer_comes_in_parts_and_then_as_its_message(tools):
    branch = Branch(chat_model=Writes(LAST), tools=[add])
    items = await all_of(branch.run("What is 1 + 4?", tools=tools, parts=True))
    assert texts(items) == ["Instruction", "It ", "is ", "5.", "AssistantResponse"]
    assert items[-1].response == "It is 5."
    assert held(branch) == ["Instruction", "AssistantResponse"]


async def test_a_call_is_in_no_part_and_what_comes_after_it_is_given_at_the_end():
    branch = Branch(chat_model=Writes(CALL, LAST), tools=[add])
    items = await all_of(branch.run("What is 1 + 4?", tools=True, parts=True))
    assert texts(items) == [
        "Instruction",
        "I add ",
        "them.\n",
        " Then I say it.",
        "AssistantResponse",
        "ActionRequest",
        "ActionResponse",
        *LAST,
        "AssistantResponse",
    ]
    assert items[4].response == "I add them.\n Then I say it."


@pytest.mark.parametrize(
    ("pieces", "given"),
    [
        # it begins like a call, and the next piece shows that it is none
        (["Milk has <la", "ctose in it."], ["Milk has ", "<lactose in it."]),
        (["Go O", "UT of", " here"], ["Go ", "OUT of", " here"]),
        (["1 <", " 2"], ["1 ", "< 2"]),
        # a tag that is quoted is prose, which only the end of the text shows
        (["Write `<lact a>", "x()</lact>`", "."], ["Write `", "<lact a>x()</lact>`."]),
    ],
)
async def test_a_text_that_begins_like_a_call_and_is_none_is_given(pieces, given):
    branch = Branch(chat_model=Writes(pieces), tools=[add])
    items = await all_of(branch.run("Tell me.", tools=True, parts=True))
    assert texts(items) == ["Instruction", *given, "AssistantResponse"]
    assert items[-1].response == "".join(pieces)


async def test_a_call_that_is_never_closed_is_given_with_the_text_it_is_read_as():
    branch = Branch(chat_model=Writes(["I call <lact a", ">x()", " now."], LAST), tools=[add])
    items = await all_of(branch.run("Tell me.", tools=True, parts=True))
    assert texts(items)[:4] == ["Instruction", "I call ", "<lact a>x() now.", "AssistantResponse"]
    assert items[3].response == "I call <lact a>x() now."
    assert texts(items)[4:] == [*LAST, "AssistantResponse"]


BITS = st.sampled_from(
    [
        "<lact a>x()</lact>",
        "<lvar b>v</lvar>",
        "OUT{x: 1}",
        "`",
        "<",
        "lact",
        "<lvar",
        ">",
        " ",
        "word",
        "O",
        "UT",
        "{",
        "\n",
    ]
)


@given(st.lists(BITS, max_size=12), st.lists(st.integers(0, 120), max_size=12))
def test_the_parts_joined_are_the_text_the_message_has(bits, cuts):
    text, got = "".join(bits), []
    parts = Parts(got.append, lndl._BEGINS)
    ends = sorted({min(c, len(text)) for c in cuts} | {len(text)})
    for start, end in zip([0, *ends], ends, strict=False):
        parts.add(AnswerPart(text[start:end]))
    first = lndl._OPEN.search(text)
    early = "".join(p.text for p in got)
    assert text.startswith(early) and len(early) <= (first.start() if first else len(text))
    said = lndl.prose(text)
    parts.end(said)
    assert "".join(p.text for p in got).strip() == said.strip()


@pytest.mark.parametrize(
    ("pieces", "given"),
    [
        (["Hi \ud83d", "\ude00."], ["Hi ", "\U0001f600."]),
        (["Hi", "\ud83d", "\ude00"], ["Hi", "\U0001f600"]),
        # its other half never comes
        (["Hi \ud83d", " there"], ["Hi ", "\ufffd there"]),
        (["Hi \ud83d"], ["Hi ", "\ufffd"]),
        (["Hi \ud83d", "<", "lac"], ["Hi ", "\ufffd", "<lac"]),
    ],
)
async def test_an_emoji_cut_between_two_pieces_is_given_whole(pieces, given):
    branch = Branch(chat_model=Writes(pieces), tools=[add])
    items = await all_of(branch.run("Tell me.", tools=True, parts=True))
    assert texts(items) == ["Instruction", *given, "AssistantResponse"]
    assert items[-1].response == "".join(given)


async def test_an_attempt_that_is_made_again_has_the_next_number():
    branch = Branch(chat_model=Writes(["It i", 2, *LAST]))
    items = await all_of(branch.run("What is 1 + 4?", parts=True))
    assert items[1:-1] == [AnswerPart("It i", 1), *(AnswerPart(text, 2) for text in LAST)]
    assert items[-1].response == "It is 5."


async def test_an_attempt_that_fails_within_a_call_leaves_nothing_of_it():
    branch = Branch(chat_model=Writes([*CALL[:3], 2, *LAST]), tools=[add])
    items = await all_of(branch.run("What is 1 + 4?", tools=True, parts=True))
    assert [(p.text, p.attempt) for p in items[1:-1]] == [
        ("I add ", 1),
        ("them.\n", 1),
        *((text, 2) for text in LAST),
    ]


@pytest.mark.parametrize(
    ("answer", "given"),
    [
        (["Let me ", 2, "<lact a1>add(a=1)", "</lact>"], [("Let me ", 1), ("", 2)]),
        (["Let me ", 2, "<lact a1>", 3, "<lact a1>add(a=1)</lact>"], [("Let me ", 1), ("", 2)]),
        (["Let me ", 2, "<la", "ctose"], [("Let me ", 1), ("", 2), ("<lactose", 2)]),
        # the reader has nothing of the attempt that failed
        (["<lact a1>", 2, "<lact a1>add(a=1)</lact>"], []),
    ],
)
async def test_an_attempt_that_shows_no_text_says_that_the_one_before_it_failed(answer, given):
    branch = Branch(chat_model=Writes(answer, LAST), tools=[add])
    items = await all_of(branch.run("What is 1 + 2?", tools=True, parts=True))
    first = items[1 : texts(items).index("AssistantResponse")]
    assert [(p.text, p.attempt) for p in first] == given


@pytest.mark.parametrize("tools", [None, True])
async def test_without_parts_a_run_gives_messages_and_the_record_is_the_same(tools):
    stores, runs = [Kept(), Kept()], []
    answers = [CALL, LAST] if tools else [LAST]
    for store, asked in zip(stores, ({}, {"parts": True}), strict=True):
        model = Writes(*answers)
        branch = Branch(chat_model=model, store=store, tools=[add])
        runs.append(await all_of(branch.run("What is 1 + 4?", tools=tools, **asked)))
        assert bool(model.given) is bool(asked)
    assert all(isinstance(item, RoledMessage) for item in runs[0])
    messages = [[m for m in run if isinstance(m, RoledMessage)] for run in runs]
    assert [m.content.rendered for m in messages[0]] == [m.content.rendered for m in messages[1]]
    rows = [await store.messages(store.opened[0]) for store in stores]
    assert len(rows[0]) == len(rows[1]) > 1
    for row, same in zip(*rows, strict=True):
        assert [row[k] for k in ("kind", "text", "turn")] == [
            same[k] for k in ("kind", "text", "turn")
        ]


@pytest.mark.parametrize("tools", [None, True])
async def test_a_reader_that_leaves_within_an_answer_ends_the_call(tools):
    store, turns = Kept(), []
    model = Writes(["It ", asyncio.Event()], ["Hi"])
    branch = Branch(chat_model=model, store=store, tools=[add], on_turn=turns.append)
    run = branch.run("What is 1 + 4?", tools=tools, parts=True)
    async for item in run:
        if isinstance(item, AnswerPart):
            break
    await asyncio.wait_for(run.aclose(), 5)
    assert model.cut == 1
    assert held(branch) == ["Instruction"] and [t.role for t in turns] == ["user"]
    assert await store.outcomes() == ["stopped"]
    (asked, answered) = branch.actor.bus.events("model.")
    assert (asked.kind, answered.kind) == ("model.asked", "model.answered")
    assert (answered.payload["status"], answered.payload["error"]) == ("error", "CancelledError")
    assert await asyncio.wait_for(branch.chat("Again"), 5) == "Hi"


@pytest.mark.parametrize("tools", [None, True])
@pytest.mark.parametrize("order", ["cancel", "break"])
async def test_an_order_to_stop_is_read_at_each_part(tools, order):
    gate = asyncio.Event()
    model = Writes(["It ", gate, "is ", asyncio.Event()])
    branch = Branch(chat_model=model, tools=[add])
    got, raised = [], None
    try:
        async for item in branch.run("What is 1 + 4?", tools=tools, parts=True):
            got.append(item)
            if isinstance(item, AnswerPart):
                branch.control(order, reason="enough")
                gate.set()
    except LoopBreak as e:
        raised = e.reason
    assert texts(got) == ["Instruction", "It "]
    assert raised == ("enough" if order == "break" else None)
    assert model.cut == 1 and held(branch) == ["Instruction"]


@pytest.mark.parametrize("tools", [None, True])
async def test_a_function_gives_no_parts(tools):
    branch = New("It is 5.", tools=[add]).branch
    items = await all_of(branch.run("What is 1 + 4?", tools=tools, parts=True))
    assert texts(items) == ["Instruction", "AssistantResponse"]


async def test_a_slow_reader_does_not_hold_the_model_back():
    model = Writes(list("abcdef"))
    got = []
    async for item in Branch(chat_model=model).run("Spell.", parts=True):
        if got == ["Instruction"]:
            while len(model.given) < 6:
                await asyncio.sleep(0)
        got += texts([item])
    assert got == ["Instruction", *"abcdef", "AssistantResponse"]


async def test_a_scripted_model_gives_the_chunks_of_its_script():
    chunks = [{"type": "text", "content": text} for text in LAST]
    model = scripted_imodel([StreamResponse(chunks=chunks), TextResponse(content="Whole.")])
    branch = Branch(chat_model=model)
    items = await all_of(branch.run("What is 1 + 4?", parts=True))
    assert texts(items) == ["Instruction", *LAST, "AssistantResponse"]
    assert isinstance(items[-1], AssistantResponse) and items[-1].response == "It is 5."
    assert texts(await all_of(branch.run("Again?", parts=True)))[1] == "Whole."
