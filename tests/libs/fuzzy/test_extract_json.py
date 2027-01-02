"""`extract_json`: the JSON of a text that is JSON, or of its ```json blocks."""

import json
import time

import pytest

from lionagi.ln.fuzzy import extract_json


@pytest.mark.parametrize("fuzzy", [False, True])
def test_a_text_that_is_json_and_one_block_give_their_value(fuzzy):
    for text in (
        '{"a": 1}',
        ['{"a":', "1}"],
        'Here:\n```json\n{"a": 1}\n```\nDone.',
        ["```json", '{"a": 1}', "```"],
    ):
        assert extract_json(text, fuzzy_parse=fuzzy) == {"a": 1}
    assert extract_json(
        '```json\n{"a": 1}\n```', fuzzy_parse=fuzzy, return_one_if_single=False
    ) == [{"a": 1}]


@pytest.mark.parametrize("fuzzy", [False, True])
@pytest.mark.parametrize(
    "text",
    ["", "no json here", "{not json}", "```python\nprint(1)\n```", "```json\n{not json}\n```"],
)
def test_a_text_without_json_gives_an_empty_list(text, fuzzy):
    assert extract_json(text, fuzzy_parse=fuzzy) == []


def test_blocks_come_in_their_order_without_those_that_cannot_be_read():
    text = "\n".join(
        f"text\n```json\n{body}\n```"
        for body in ('{"a": 1}', "{not json}", "{'b': 2}", '[3, {"c": 4')
    )
    assert extract_json(text) == [{"a": 1}]
    assert extract_json(text, fuzzy_parse=True) == [{"a": 1}, {"b": 2}, [3, {"c": 4}]]


def test_a_text_longer_than_the_bound_is_refused_whole_and_in_lines():
    assert extract_json("[1]", max_size=3) == [1]
    for text in ("[12]", ["[12]"], ["[1", "]"]):
        with pytest.raises(ValueError, match="exceeds maximum"):
            extract_json(text, max_size=3)


def test_a_fence_inside_a_json_string_does_not_end_the_block():
    """A JSON string holds its newlines as escapes, so a fence it carries never starts a line."""
    payload = {"content": "# notes\n```python\nprint(1)\n```\n", "n": 1}
    for body in (json.dumps(payload), json.dumps(payload, indent=2)):
        text = "Plan:\n```json\n" + body + "\n```\nDone."
        assert extract_json(text) == payload
        assert extract_json(text, fuzzy_parse=True) == payload


def test_a_closing_fence_may_be_indented_longer_or_followed_by_spaces():
    assert extract_json('````json\n{"a": 1}\n```` \n') == {"a": 1}
    assert extract_json('  ```json\n{"a": 1}\n  ```') == {"a": 1}
    assert extract_json('```json\r\n{"a": 1}\r\n```\r\n') == {"a": 1}


def test_an_indented_block_beside_a_top_level_block_is_read_with_it():
    # A block in a list item is indented four spaces or more; each block is read.
    text = '1. first\n\n    ```json\n    {"a": 1}\n    ```\n\nthen\n```json\n{"b": 2}\n```'
    assert extract_json(text, return_one_if_single=False) == [{"a": 1}, {"b": 2}]
    assert extract_json('\t```json\n{"a": 1}\n\t```') == {"a": 1}


def test_a_block_on_one_line_beside_a_fenced_block_is_read_in_its_place():
    text = 'first\n```json\n{"a": 1}\n```\nthen ```json {"b": 2}``` and\n```json\n{"c": 3}\n```'
    assert extract_json(text, return_one_if_single=False) == [{"a": 1}, {"b": 2}, {"c": 3}]
    assert extract_json('```json\n{"a": 1}\n```\nand ```json {"b": 2}```') == [{"a": 1}, {"b": 2}]


def test_a_span_beside_a_fenced_block_that_does_not_parse_leaves_the_single_result():
    text = 'first\n```json\n{"a": 1}\n```\nthen ```json {not json} ``` and ```json```'
    for fuzzy in (False, True):
        assert extract_json(text, fuzzy_parse=fuzzy) == {"a": 1}
    assert extract_json(text, return_one_if_single=False) == [{"a": 1}]


def test_a_fenced_block_that_does_not_parse_still_counts_toward_the_result():
    # The blocks on lines of their own count as found whether or not they parse, as do all
    # spans when the text has no such block.
    assert extract_json('```json\n{not json}\n```\nthen ```json {"b": 2} ```') == [{"b": 2}]
    assert extract_json('```json\n{"a": 1}\n```\n\n```json\n{not json}\n```') == [{"a": 1}]
    assert extract_json('```json {not json} ``` and ```json {"b": 2} ```') == [{"b": 2}]


def test_a_stray_json_span_beside_a_block_leaves_the_block():
    text = 'Result:\n```json\n{"n": 3}\n```\nwrapped in ```json``` as asked'
    assert extract_json(text) == {"n": 3}


def test_a_block_whose_fences_share_its_lines_is_still_read():
    assert extract_json('```json {"a": 1} ```') == {"a": 1}
    assert extract_json('see ```json\n{"a": 1}```') == {"a": 1}


def test_each_block_of_several_is_read_with_its_own_inner_fences():
    first = {"content": "```sh\nls\n```"}
    second = {"k": "v"}
    text = "```json\n" + json.dumps(first) + "\n```\nthen\n```json\n" + json.dumps(second) + "\n```"
    assert extract_json(text, return_one_if_single=False) == [first, second]


@pytest.mark.parametrize("blank", [" ", "\n", " \n"])
def test_a_fence_that_only_blanks_follow_is_read_in_the_time_its_length_takes(blank):
    """The time grew with the cube of the length: ten seconds for 4,000 spaces."""
    begun = time.process_time()
    assert extract_json("```json" + blank * 50_000) == []
    assert time.process_time() - begun < 5
