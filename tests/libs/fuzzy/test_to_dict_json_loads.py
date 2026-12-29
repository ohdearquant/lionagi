"""to_dict decodes JSON text through json_loads, with its refusals and its nesting bound."""

import json

import pytest

from lionagi.ln import _json_load
from lionagi.ln._json_load import JSONDecodeError
from lionagi.ln.fuzzy._to_dict import _object_to_mapping_like, to_dict

_BOUND = _json_load._MAX_DEPTH
# Each level below the innermost opens with '{"a":', five characters.
_LEVEL = len('{"a":')


def _nested_object(depth: int) -> str:
    """A JSON object nested ``depth`` levels deep."""
    return '{"a":' * (depth - 1) + "{}" + "}" * (depth - 1)


class _SerializesTo:
    """An object whose own ``to_json`` returns fixed text."""

    def __init__(self, text: str) -> None:
        self._text = text

    def to_json(self) -> str:
        return self._text


@pytest.mark.parametrize("text", ['{"b": NaN}', '{"b": Infinity}', '{"b": 1e999}'])
def test_a_constant_or_an_overflowing_number_in_a_json_string_is_refused(text):
    with pytest.raises(JSONDecodeError):
        to_dict(text)
    assert to_dict(text, suppress=True) == {}


def test_a_json_string_at_the_nesting_bound_loads():
    assert set(to_dict(_nested_object(_BOUND))) == {"a"}


def test_a_json_string_past_the_nesting_bound_is_refused_at_its_opener():
    with pytest.raises(JSONDecodeError) as caught:
        to_dict(_nested_object(_BOUND + 1))
    assert caught.value.pos == _LEVEL * _BOUND


def test_the_nesting_bound_holds_when_decoder_options_are_passed():
    assert set(to_dict(_nested_object(_BOUND), parse_float=float)) == {"a"}
    with pytest.raises(JSONDecodeError) as caught:
        to_dict(_nested_object(_BOUND + 1), parse_float=float)
    assert caught.value.pos == _LEVEL * _BOUND


def test_decoder_options_the_caller_passes_decide_constants():
    assert to_dict('{"b": NaN}', parse_constant=lambda name: name) == {"b": "NaN"}


def test_a_decoder_class_the_caller_passes_is_used():
    class Wrapping(json.JSONDecoder):
        def decode(self, s):
            return {"custom": super().decode(s)}

    assert to_dict('{"a": 1}', cls=Wrapping) == {"custom": {"a": 1}}


@pytest.mark.parametrize("text", ['{"x": NaN}', _nested_object(_BOUND + 1)])
def test_an_objects_own_json_text_is_decoded_by_json_loads(text):
    with pytest.raises(JSONDecodeError):
        _object_to_mapping_like(_SerializesTo(text))


def test_an_objects_own_valid_json_text_still_converts():
    assert _object_to_mapping_like(_SerializesTo('{"x": 1}')) == {"x": 1}
    assert to_dict(_SerializesTo('{"x": 1}')) == {"x": 1}
