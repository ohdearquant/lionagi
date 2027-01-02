# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The request of a tool call and the response to it."""

from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lionagi.conversation.message import (
    ActionRequest,
    ActionRequestContent,
    ActionResponse,
    ActionResponseContent,
    MessageRole,
)


class _A(BaseModel):
    a: int = 1


BOTH = [(ActionRequest, ActionRequestContent), (ActionResponse, ActionResponseContent)]


@pytest.mark.parametrize(("message", "content"), BOTH)
def test_content_is_given_as_an_object_a_dict_or_nothing(message, content):
    given = content(function="f", arguments={"a": 1})
    assert message(content=given).content is given
    made = message(content={"function": "f", "arguments": {"a": 1}})
    assert made.content == given and (made.function, made.arguments) == ("f", {"a": 1})
    assert message(content=None).content == content() == content.from_dict({})
    assert made.role is given.role is MessageRole.ACTION
    for wrong in ("text", 5, [1]):
        with pytest.raises(TypeError, match=f"content must be dict or {content.__name__}"):
            message(content=wrong)
    with pytest.raises(AttributeError):
        given.unknown = 1


@pytest.mark.parametrize(
    ("content", "nested", "partner"),
    [
        (ActionRequestContent, "action_request", "action_response_id"),
        (ActionResponseContent, "action_response", "action_request_id"),
    ],
)
def test_the_nested_form_of_older_records_is_read(content, nested, partner):
    call = {"function": "f", "arguments": {"a": 1}}
    flat = content.from_dict({**call, partner: 12})
    assert getattr(flat, partner) == "12"
    assert content.from_dict({nested: call, partner: "12"}) == flat
    assert content.from_dict({nested: {}}) == content()
    assert content.from_dict(flat.to_dict()) == flat


def test_the_output_is_read_from_the_nested_form():
    read = ActionResponseContent.from_dict({"action_response": {"function": "f", "output": [1]}})
    assert read == ActionResponseContent(function="f", output=[1])


def test_a_function_is_named_by_a_text_or_a_callable():
    def search():
        pass

    class Named:
        __name__ = "other"

        def __call__(self):
            pass

    call = SimpleNamespace(function="inner")
    for given, name in (
        ("search", "search"),
        (search, "search"),
        (Named(), "other"),
        (call, "inner"),
    ):
        assert ActionRequestContent.from_dict({"function": given}).function == name
        assert ActionResponseContent.from_dict({"function": given}).function == name
    for content in (ActionRequestContent, ActionResponseContent):
        with pytest.raises(ValueError, match="Function must be a string or callable"):
            content.from_dict({"function": 123})


def test_arguments_are_a_copy():
    given = {"a": [1]}
    content = ActionRequestContent.from_dict({"function": "f", "arguments": given})
    given["a"].append(2)
    assert content.arguments == {"a": [1]}


@pytest.mark.parametrize("content", [ActionRequestContent, ActionResponseContent])
def test_arguments_are_those_of_one_call(content):
    for one in ({"a": 1}, _A(), '{"a": 1}', '[{"a": 1}]', [{"a": 1}], [_A()], ['{"a": 1}']):
        assert content.from_dict({"arguments": one}).arguments == {"a": 1}
    for none in (None, "", [], (), "[]", "{}"):
        assert content.from_dict({"arguments": none}).arguments == {}
    two = [{"a": 1}, {"b": 2}]
    for wrong in ("no json", "5", 5, two, '[{"a": 1}, {"b": 2}]', {1, 2}, [1]):
        with pytest.raises(ValueError, match="Arguments must be a dictionary"):
            content.from_dict({"function": "f", "arguments": wrong})


@pytest.mark.usefixtures("no_collection")
def test_arguments_too_deep_to_copy_are_kept():
    deep = {}
    for _ in range(5_000):
        deep = {"a": deep}
    kept = ActionRequestContent.from_dict({"function": "f", "arguments": {"deep": deep}})
    assert kept.arguments["deep"] is deep
    while deep:  # taken apart by hand: the interpreter would go down all of it at once
        deep = deep.pop("a")


def test_a_response_and_its_request_name_each_other():
    request = ActionRequest(content={"function": "f", "arguments": {"a": 1}})
    assert not request.is_responded()
    response = ActionResponse.answering(request, [1], sender="tool", recipient="user")
    assert request.is_responded()
    assert request.content.action_response_id == str(response.id)
    assert response.content.request_id == response.content.action_request_id == str(request.id)
    assert (response.function, response.arguments, response.output) == ("f", {"a": 1}, [1])
    assert (response.sender, response.recipient) == ("tool", MessageRole.USER)
    assert response.content.result == [1]


def test_a_response_with_an_error_did_not_succeed():
    failed = ActionResponseContent(function="f", error="timeout")
    for content in (
        failed,
        ActionResponseContent.from_dict(failed.to_dict()),
        ActionResponseContent.from_dict({"action_response": {"function": "f", "error": "timeout"}}),
    ):
        assert content.error == "timeout" and not content.success
    assert ActionResponseContent(function="f", output=1).success


def test_the_text_of_a_request():
    content = ActionRequestContent(function="f", arguments={"a": 1, "b": {"c": True}, "d": [1, 2]})
    text = "Function: f\nArguments:\n  a: 1\n  b:\n    c: true\n  d:\n  - 1\n  - 2"
    assert content.rendered == text
    assert ActionRequest(content=content).chat_msg == {"role": "action", "content": text}
    assert ActionRequestContent(function="f").rendered == "Function: f"


@pytest.mark.parametrize(
    ("output", "shown"),
    [
        (3, "\nOutput: 3"),
        (0, "\nOutput: 0"),
        (False, "\nOutput: false"),
        ({"x": [1]}, "\nOutput:\n  x:\n  - 1"),
        (None, "\nOutput: null"),
        ("", "\nOutput: ''"),
        ([], "\nOutput: []"),
        ({}, "\nOutput: {}"),
    ],
)
def test_the_text_of_a_response(output, shown):
    content = ActionResponseContent(function="f", arguments={"a": 1}, output=output)
    assert content.rendered == "Function: f\nArguments:\n  a: 1" + shown
    content.arguments, content.error = {}, "timeout"
    shown = "" if output is None else shown
    assert content.rendered == f"Function: f{shown}\nError: timeout"
