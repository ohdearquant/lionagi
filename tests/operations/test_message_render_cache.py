# Copyright (c) 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A stored message is rendered once for all the requests it is in, and again when what is shown of it changed."""

import copy
import pickle
from typing import Any

import pytest
from pydantic import BaseModel, Field

from lionagi import Branch
from lionagi.conversation._compile import compile_chat
from lionagi.conversation._messages import _instruction_of
from lionagi.protocols.messages import AssistantResponse
from lionagi.protocols.messages.instruction import Instruction, InstructionContent


class _SelectionResponse(BaseModel):
    """A response model defined at module level, so a rendered instruction carrying it pickles."""

    selected: list[Any] = Field(default_factory=list)


class _Held(BaseModel):
    value: str


def _branch(**shown):
    """A Branch whose first message is past: an instruction that was answered."""
    branch = Branch()
    message = branch.msgs.add(_instruction_of(**{"instruction": "historic", **shown}))
    branch.msgs.add(AssistantResponse(content={"assistant_response": "answered"}))
    return branch, message


def _asked(branch) -> str:
    """The first turn of the next request."""
    made = compile_chat(branch, _instruction_of(instruction="next"), progression=None, blocks=())
    return str(made.history[0].content)


def _counted(monkeypatch) -> list[str]:
    """The instruction of each content that is rendered from here on."""
    seen: list[str] = []
    rendered = InstructionContent.rendered

    def count(content):
        seen.append(content.instruction)
        return rendered.fget(content)

    monkeypatch.setattr(InstructionContent, "rendered", property(count))
    return seen


def test_a_past_message_is_rendered_once_until_it_changes(monkeypatch):
    branch, message = _branch(context=[{"a": 1, "b": [1, 2, 3]}, ("x", {"y": None})])
    seen = _counted(monkeypatch)
    first = _asked(branch)
    assert seen.count("historic") == 1
    assert _asked(branch) == _asked(branch) == first
    assert seen.count("historic") == 1

    message.content.prompt_context[0]["b"].append("four")
    assert "four" in _asked(branch)
    assert _asked(branch) != first
    assert seen.count("historic") == 2


def test_what_is_not_shown_of_a_past_message_does_not_render_it_again(monkeypatch):
    branch, message = _branch(tool_schemas=[{"name": "look"}], response_format={"answer": "text"})
    first = _asked(branch)
    seen = _counted(monkeypatch)
    message.content.tool_schemas[0]["name"] = "find"
    message.content.response_format = None
    assert _asked(branch) == first
    assert "historic" not in seen


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (1, True),
        (0, False),
        (1, 1.0),
        (0.0, -0.0),
        (["a"], ("a",)),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
    ],
)
def test_values_that_are_equal_and_read_otherwise_are_told_apart(before, after):
    branch, message = _branch(context=[{"n": before}])
    _asked(branch)
    message.content.prompt_context[0]["n"] = after
    assert _asked(branch) == _asked(_branch(context=[{"n": after}])[0])


def test_another_content_is_rendered():
    branch, message = _branch()
    assert "historic" in _asked(branch)
    message.update(instruction="replaced")
    assert "replaced" in _asked(branch) and "historic" not in _asked(branch)


def test_a_change_in_one_branch_is_not_seen_in_another():
    (first, message), (second, _) = _branch(), _branch()
    before = _asked(second)
    message.content.instruction = "changed"
    assert "changed" in _asked(first)
    assert _asked(second) == before


@pytest.mark.parametrize("field", ["context", "response_format"])
def test_a_change_of_the_callers_own_dict_does_not_reach_the_message(field):
    given = {"answer": {"description": "before"}}
    content = _instruction_of(
        instruction="historic", **{field: [given] if field == "context" else given}
    ).content
    given["answer"]["description"] = "after"
    assert "before" in content.rendered and "after" not in content.rendered

    held = [{"n": "before"}]
    content.prompt_context = held
    held[0]["n"] = "after"
    assert content.prompt_context == [{"n": "before"}]


@pytest.mark.parametrize("where", ["value", "tuple"])
def test_an_object_is_shown_as_it_is_now(where):
    held = _Held(value="draft")
    shown = {"value": {"item": held}, "tuple": (held,)}[where]
    branch, message = _branch(context=[shown])
    assert "draft" in _asked(branch)
    held.value = "final"
    assert "final" in _asked(branch) and "draft" not in _asked(branch)
    assert "final" in message.chat_msg["content"]


def test_a_dict_that_a_tuple_holds_is_shown_as_it_is_now():
    inner = {"menu": "draft"}
    branch, _ = _branch(context=[(inner,)])
    assert "draft" in _asked(branch)
    inner["menu"] = "final"
    assert "final" in _asked(branch) and "draft" not in _asked(branch)


def test_an_array_is_not_taken_for_the_bytes_it_has():
    branch, message = _branch(context=[{"n": b"ab"}])
    assert "YWI=" in _asked(branch)
    message.content.prompt_context[0]["n"] = bytearray(b"ab")
    with pytest.raises(TypeError, match="not JSON serializable"):
        _asked(branch)


@pytest.mark.parametrize("times", [1, 2])
@pytest.mark.parametrize("by", [list, tuple])
@pytest.mark.usefixtures("no_collection")
def test_a_context_that_holds_itself_is_kept_as_it_is(by, times):
    inner: list = []
    cyclic = by([inner]) if by is tuple else inner
    inner.extend([cyclic] * times)
    branch, message = _branch(plain_content="stable", context=[cyclic])
    assert message.chat_msg["content"] == "stable"
    assert _asked(branch) == _asked(branch) == "stable"
    assert not message._render_cache


@pytest.mark.parametrize(
    "clone", [copy.deepcopy, lambda m: pickle.loads(pickle.dumps(m))], ids=["deepcopy", "pickle"]
)
def test_a_clone_begins_with_nothing_rendered_and_changes_alone(clone):
    branch, message = _branch(context=[{"nested": [1]}])
    before = _asked(branch)
    assert message._render_cache

    other = clone(message)
    assert not other._render_cache and message._render_cache
    assert other.rendered == message.rendered
    other.content.prompt_context.append({"more": [2]})
    assert "more" in other.rendered
    assert _asked(branch) == before


@pytest.mark.parametrize("shown", [_SelectionResponse, _SelectionResponse(selected=["x"])])
def test_a_message_with_a_model_as_its_format_pickles_after_it_was_rendered(shown):
    message = Instruction(content=InstructionContent(instruction="model", response_format=shown))
    rendered = message.rendered  # keeps the schema and the example of the class
    for protocol in (2, pickle.HIGHEST_PROTOCOL):
        assert pickle.loads(pickle.dumps(message, protocol=protocol)).rendered == rendered
    assert copy.deepcopy(message).rendered == rendered
