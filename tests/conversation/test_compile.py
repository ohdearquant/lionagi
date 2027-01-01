"""The compile sends the text lionagi 1.x sends (ADR-0158 D2), whatever the conversation holds. The conversations
are random, each the same in every run, and each request is compared with the one 1.x made of the same conversation."""

import random
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lionagi._errors import EmptyOutgoingContentError
from lionagi.conversation._compile import compile_chat
from lionagi.conversation._messages import _instruction_of
from lionagi.conversation.branch import Branch
from lionagi.protocols.messages import ActionRequest, ActionResponse, AssistantResponse

from ._programs import of_1x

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
    b = Branch(system=r.choice([None, None, "You are x.", "Sys\n\n"]))
    for _ in range(r.randrange(9)):
        kind = r.random()
        if kind < 0.35:
            b.msgs.add(instruction(r, _instruction_of))
        elif kind < 0.65:
            said = r.choice(["ans", "", "  ", "two\nlines", "z" * 30])
            b.msgs.add(AssistantResponse.from_response(said))
        else:
            asked = ActionRequest(
                content={
                    "function": r.choice(["f", "g"]),
                    "arguments": {"q": r.choice([1, "a", None])},
                }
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
            b.msgs.add(asked)
            b.msgs.add(ActionResponse.answering(asked, came))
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
        return type(e).__name__


def compiled(b, asked, shown, blocks, model):
    made = compile_chat(b, asked, progression=shown, blocks=blocks or (), model=model)
    return [[t.role, as_sent(t.content)] for t in (*made.history, *made.inputs)]


def test_plain_content_is_shown_in_place_of_the_system_message():
    b = Branch(system="You are x.")
    plain = _instruction_of(instruction="one", plain_content="just this")
    after = _instruction_of(instruction="two")
    model = SimpleNamespace(tool_result_max_chars=None)
    assert compiled(b, plain, None, None, model) == [["user", "just this"]]
    assert "You are x." in compiled(b, after, None, None, model)[0][1]
    b.msgs.add(plain)
    b.msgs.add(AssistantResponse.from_response("yes"))
    said = [text for _, text in compiled(b, after, None, None, model)]
    assert said[:2] == ["just this", "yes"] and "You are x." not in said[2]


def test_a_message_keeps_its_turn_until_it_changes():
    b, model = Branch(), SimpleNamespace(tool_result_max_chars=None)
    first = _instruction_of(instruction="one", context=[{"notes": ["old"]}])
    answer = AssistantResponse.from_response("yes")
    b.msgs.add(first)
    b.msgs.add(answer)
    asked = _instruction_of(instruction="now")

    def history():
        return compile_chat(b, asked, model=model).history

    kept = history()
    assert all(a is c for a, c in zip(kept, history(), strict=True))

    first.content.prompt_context[0]["notes"].append("new")  # deep inside, and seen
    changed = history()
    assert "new" in changed[0].content and changed[1] is kept[1]

    answer.content = AssistantResponse.from_response(
        "no"
    ).content  # another content of the same age
    assert history()[1].content == "no"

    other = Branch()  # a shallow copy shares what was rendered, and is another message
    other.msgs.add(copy := first.model_copy(update={"id": asked.id}))
    (turn,) = compile_chat(
        other, _instruction_of(instruction="then"), model=model, apart=True
    ).history[:1]
    assert turn.messages == (str(copy.id),) and turn.content == changed[0].content


def test_an_empty_progression_shows_no_earlier_message():
    b = Branch()
    b.msgs.add(_instruction_of(instruction="before"))
    b.msgs.add(AssistantResponse.from_response("yes"))
    asked = _instruction_of(instruction="now")
    model = SimpleNamespace(tool_result_max_chars=None)
    said = str(compiled(b, asked, [], None, model))
    assert "now" in said and "before" not in said
    assert "before" in str(compiled(b, asked, None, None, model))


@pytest.mark.parametrize("hundred", range(2))
def test_the_request_is_the_one_1x_makes(hundred):
    made_by_1x, compared = of_1x("requests_of_1x"), 0
    for seed in range(hundred * 100, hundred * 100 + 100):
        r = random.Random(seed)
        b = conversation(r)
        asked = instruction(r, _instruction_of)
        shown = [uid for uid in b.msgs.progression if r.random() < 0.6]
        shown = r.choice([None, None, None, None, shown, shown, []])
        if shown and r.random() < 0.2:
            r.shuffle(shown)
        blocks = r.choice([None, [], ["block one"], ["block a", "block b\nc"], ["  "]])
        model = SimpleNamespace(tool_result_max_chars=r.choice([None, None, 1024, 2048]))

        stored = [m.to_dict() for m in b.messages]
        for _ in range(2):  # the first renders the messages, and the second takes what was rendered
            got = outcome(lambda: compiled(b, asked, shown, blocks, model))  # noqa: B023
            if "read_result" in str(
                made_by_1x[seed]
            ):  # a cut result named a tool that is not in 2.0
                assert "the middle is left out" in str(got) and "read_result" not in str(got)
            else:
                assert got == made_by_1x[seed], f"conversation {seed}"
        assert [m.to_dict() for m in b.messages] == stored
        compared += isinstance(got, list)
    assert compared > 60, "most of the conversations make a request"
