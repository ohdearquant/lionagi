# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Which answer of a script is given to which call, and what a script is read from."""

import copy
import json

import pytest
from pydantic import ValidationError

from lionagi.testing import ScriptExhaustedError, ScriptModel


def _text(content, **when):
    return {"type": "text", "content": content, **({"when": when} if when else {})}


def _stream(chunk):
    return {"type": "stream", "chunks": [{"type": "text", "content": "It is "}, chunk]}


def _play(script, *prompts):
    """The answer to each prompt and why it was that one. Every call has the tool `lookup`."""
    return [
        (entry.content, why)
        for index, prompt in enumerate(prompts)
        for entry, why in [
            script.next(
                {
                    "messages": [{"role": "user", "content": prompt}],
                    "tools": [{"function": {"name": "lookup"}}],
                },
                index,
            )
        ]
    ]


@pytest.mark.parametrize(
    ("when", "why"),
    [
        ({"prompt_contains": "Weather"}, "when:prompt_contains:'Weather'"),
        ({"prompt_regex": r"^the \w+$"}, r"when:prompt_regex:'^the \\w+$'"),
        ({"has_tool": "lookup", "call_index": 1}, "when:has_tool:'lookup'"),
        ({"prompt_contains": "the", "prompt_regex": "er$"}, "when:prompt_contains:'the'"),
        ({"call_index": 1}, "when:call_index:1"),
        ({"after_calls": 1}, "when:after_calls:1"),
    ],
)
def test_an_answer_with_a_condition_is_given_once_and_only_when_it_holds(when, why):
    script = ScriptModel.from_responses([_text("asked", **when), _text("one"), _text("two")])
    said = [("one", "positional"), ("asked", why), ("two", "positional")]
    for _ in range(2):
        assert not script.exhausted
        assert _play(script, "Hi", "the weather", "the weather") == said
        assert script.exhausted and script.cursor == 3
        with pytest.raises(ScriptExhaustedError, match="call_index=0; only 2 positional"):
            _play(script, "the weather")
        script.reset()


@pytest.mark.parametrize(
    "when",
    [
        {"has_tool": "other"},
        {"prompt_contains": "no"},
        # each has one that holds
        {"prompt_contains": "Hi", "prompt_regex": "no"},
        {"prompt_contains": "Hi", "has_tool": "other"},
        {"prompt_regex": "Hi", "has_tool": "other"},
        {"has_tool": "lookup", "after_calls": 1},
    ],
)
@pytest.mark.parametrize("mode", ["auto", "when_only"])
def test_an_answer_whose_condition_never_holds_is_never_given(when, mode):
    script = ScriptModel.from_responses([_text("asked", **when)], mode=mode)
    with pytest.raises(ScriptExhaustedError, match="last user message='Hi'"):
        _play(script, "Hi")


def test_a_script_is_read_from_a_file(tmp_path):
    path = tmp_path / "script.json"
    path.write_text(json.dumps({"version": 1, "responses": [_text("read")]}))
    assert _play(ScriptModel.coerce(path), "Hi") == [("read", "positional")]


@pytest.mark.parametrize("kind", [list, dict, ScriptModel])
def test_a_script_shares_nothing_with_what_it_was_made_of(kind):
    given = [{"type": "tool_call", "name": "lookup", "arguments": {"key": "value"}}]
    if kind is not list:
        given = {"version": 1, "responses": given}
    if kind is ScriptModel:
        given = ScriptModel.coerce(given)
    before = copy.deepcopy(given)
    one, other = ScriptModel.coerce(given), ScriptModel.coerce(given)
    entry, _ = one.next({}, 0)
    entry.arguments["key"] = "changed"
    assert one.exhausted and not other.exhausted
    assert other.next({}, 0)[0].arguments == {"key": "value"}
    assert given == before


@pytest.mark.parametrize(
    ("responses", "error", "match"),
    [
        ([{"type": "made_up"}], ValidationError, "made_up' found using 'type'"),
        ([{**_text("x"), "typo": 1}], ValidationError, "typo"),
        (
            [_stream({"type": "tool_use", "tool_name": "lookup"})],
            ValidationError,
            "should be 'text'",
        ),
        ([_stream({"type": "thinking", "content": "hm"})], ValidationError, "should be 'text'"),
        ([_stream({"type": "text"})], ValidationError, "content"),
        ([1], ValidationError, "responses"),
        (1, TypeError, "cannot coerce int"),
    ],
)
def test_what_is_not_a_script_is_refused(responses, error, match):
    with pytest.raises(error, match=match):
        ScriptModel.coerce(responses)
