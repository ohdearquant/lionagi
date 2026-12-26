"""The compile sends the text lionagi 1.x sends (ADR-0158 D2), whatever the conversation holds. The conversations
are random, each the same in every run, and 1.x's own request is what each is compared with."""

import random
from functools import partial
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lionagi._errors import EmptyOutgoingContentError
from lionagi.conversation._compile import compile_chat
from lionagi.operations.chat._prepare import _prepare_run_kwargs
from lionagi.operations.types import ChatParam
from lionagi.protocols.messages import AssistantResponse
from lionagi.session.branch import Branch as OldBranch

IMAGE = "data:image/png;base64,iVBORw0KGgo="
TEXTS = ("alpha", "line one\nline two", " ", "", "x: {y}", "你好", "trail \n", "- a\n- b")


class Shape(BaseModel):
    a: int
    b: str = "x"


def instruction(r, make):
    given = {"instruction": r.choice([r.choice(TEXTS), "do it", None])}
    if r.random() < 0.4:
        given["guidance"] = r.choice(["be brief", {"rule": ["a", "b"]}, "", "g\n\n"])
    if r.random() < 0.4:
        given["context"] = r.choice([["c1", {"k": 1}], {"only": True}, "plain", [], [1, None]])
    if r.random() < 0.2:
        given["images"] = r.choice([[IMAGE], [IMAGE, IMAGE]])
        given["image_detail"] = r.choice(["low", "high", "auto"])
    if r.random() < 0.15:
        given["plain_content"] = r.choice(["raw text", " ", ""])
    if r.random() < 0.2:
        given["response_format"] = Shape
    if r.random() < 0.2:
        given["tool_schemas"] = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    return make(**given)


def conversation(r):
    b = OldBranch(system=r.choice([None, None, "You are x.", "Sys\n\n"]))
    for _ in range(r.randrange(9)):
        kind = r.random()
        if kind < 0.35:
            b.messages.include(instruction(r, b.msgs.create_instruction))
        elif kind < 0.65:
            said = r.choice(["ans", "", "  ", "two\nlines", "z" * 30])
            b.messages.include(AssistantResponse.from_response(said))
        else:
            asked = b.msgs.create_action_request(
                function=r.choice(["f", "g"]), arguments={"q": r.choice([1, "a", None])}
            )
            came = r.choice(
                [
                    "ok",
                    {"a": 1},
                    [1, 2],
                    None,
                    "",
                    "w" * 3000,
                    {"body": "v" * 2500, "success": True},
                ]
            )
            b.messages.include(asked)
            b.messages.include(
                b.msgs.create_action_response(action_request=asked, action_output=came)
            )
    return b


def as_sent(content):
    if isinstance(content, str):
        return content
    return [
        {"type": "text", "text": part}
        if isinstance(part, str)
        else {"type": "image_url", "image_url": {"url": part.url, "detail": part.detail}}
        for part in content
    ]


def outcome(make):
    try:
        return make()
    except (EmptyOutgoingContentError, ValueError) as e:
        return type(e)


def in_1x(b, asked, shown, blocks, model):
    param = ChatParam(**({} if shown is None else {"progression": shown}))
    _, request, *_ = _prepare_run_kwargs(
        b, asked, param, ins=asked, context_blocks=blocks, imodel=model
    )
    return [(m["role"], m["content"]) for m in request["messages"]]


def compiled(b, asked, shown, blocks, model):
    made = compile_chat(b, asked, progression=shown, blocks=blocks or (), model=model)
    return [(t.role, as_sent(t.content)) for t in (*made.history, *made.inputs)]


def test_plain_content_is_shown_in_place_of_the_system_message():
    b = OldBranch(system="You are x.")
    plain = b.msgs.create_instruction(instruction="one", plain_content="just this")
    after = b.msgs.create_instruction(instruction="two")
    model = SimpleNamespace(tool_result_max_chars=None)
    for made in (in_1x, compiled):
        assert made(b, plain, None, None, model) == [("user", "just this")]
        assert "You are x." in made(b, after, None, None, model)[0][1]
    b.messages.include(plain)
    b.messages.include(AssistantResponse.from_response("yes"))
    for made in (in_1x, compiled):
        said = [text for _, text in made(b, after, None, None, model)]
        assert said[:2] == ["just this", "yes"] and "You are x." not in said[2]


def test_an_empty_progression_shows_no_earlier_message():
    b = OldBranch()
    b.messages.include(b.msgs.create_instruction(instruction="before"))
    b.messages.include(AssistantResponse.from_response("yes"))
    asked = b.msgs.create_instruction(instruction="now")
    plain = SimpleNamespace(tool_result_max_chars=None)
    cached = SimpleNamespace(
        tool_result_max_chars=None, endpoint=SimpleNamespace(places_prompt_cache=True)
    )
    for made, model in ((in_1x, plain), (in_1x, cached), (compiled, plain)):
        said = str(made(b, asked, [], None, model))
        assert "now" in said and "before" not in said
        assert "before" in str(made(b, asked, None, None, model))


@pytest.mark.parametrize("hundred", range(6))
def test_the_request_is_the_one_1x_makes(hundred):
    compared = refused = 0
    for seed in range(hundred * 100, hundred * 100 + 100):
        r = random.Random(seed)
        b = conversation(r)
        asked = instruction(r, b.msgs.create_instruction)
        shown = [uid for uid in b.msgs.progression if r.random() < 0.6]
        shown = r.choice([None, None, None, None, shown, shown, []])
        if shown and r.random() < 0.2:
            r.shuffle(shown)
        blocks = r.choice([None, [], ["block one"], ["block a", "block b\nc"], ["  "]])
        model = SimpleNamespace(tool_result_max_chars=r.choice([None, None, 1024, 2048]))

        old, new = (partial(f, b, asked, shown, blocks, model) for f in (in_1x, compiled))
        stored = [m.to_dict() for m in b.messages]
        # whichever is first renders the messages' caches, so each is
        first, second = (new, old) if seed % 2 else (old, new)
        got, wanted = outcome(first), outcome(second)
        assert got == wanted, f"conversation {seed}"
        assert [m.to_dict() for m in b.messages] == stored
        compared += isinstance(got, list)
        refused += not isinstance(got, list)
    assert compared > 60, f"{refused} of the conversations made no request at all"
