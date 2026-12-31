"""How much of a tool's result a model is shown (`tool_result_max_chars`)."""

import pytest

from lionagi.protocols.messages._result_render import _shortened


@pytest.mark.parametrize("limit", [1024, 4000, 20000])
def test_a_long_text_keeps_its_beginning_and_its_end_and_says_how_long_it_is(limit):
    text = ("evidence é🦁 0123456789 " * 6000)[:100045]
    shown = _shortened(text, limit)
    head, said, tail = shown.partition(
        "\n[... the middle is left out: this has 100,045 characters in all ...]\n"
    )
    assert said and len(shown) == limit
    assert text.startswith(head) and text.endswith(tail)
    assert len(head) > 2 * len(tail) > 0


def test_each_long_value_of_a_mapping_is_cut_by_itself():
    output = {
        "raw": "Aé🦁 " * 20000,
        "items": [{"z": 2, "a": "雪"}] * 5000,
        "short": {"z": 2, "a": 1},
        "success": "whole " * 1000,
        "error": "whole " * 1000,
        "bytes": b"not JSON" * 1000,
    }
    shown = _shortened(output, 4000)
    assert list(shown) == list(output)
    for name in ("short", "success", "error", "bytes"):
        assert shown[name] is output[name]
    assert shown["items"].startswith('[JSON preview]\n[{"a":"雪","z":2}')
    assert len(shown["items"]) == len(shown["raw"]) == 4000
    assert isinstance(output["items"], list)


@pytest.mark.parametrize("output", ["x" * 1024, "", "é", ["x" * 10000], b"binary", None])
def test_what_fits_and_what_is_no_text_or_mapping_is_shown_as_it_is(output):
    assert _shortened(output, 1024) is output
