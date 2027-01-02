"""to_dict decodes JSON text through json_loads, with its refusals."""

import json

import pytest

from lionagi.ln._json_load import JSONDecodeError
from lionagi.ln.fuzzy._to_dict import _object_to_mapping_like, to_dict

_TOO_DEEP = '{"a":' * 1_000_000 + "{}" + "}" * 1_000_000


class _SerializesTo:
    """An object whose own ``to_json`` returns fixed text."""

    def __init__(self, text: str) -> None:
        self._text = text

    def to_json(self) -> str:
        return self._text


@pytest.mark.parametrize(
    "text", ['{"b": NaN}', '{"b": Infinity}', '{"b": 1e999}', _TOO_DEEP], ids=range(4)
)
def test_what_json_loads_refuses_is_refused_in_a_json_string(text):
    with pytest.raises(JSONDecodeError):
        to_dict(text)
    assert to_dict(text, suppress=True) == {}


def test_a_text_nested_too_deep_is_refused_the_same_way_with_decoder_options():
    with pytest.raises(JSONDecodeError):
        to_dict(_TOO_DEEP, parse_float=float)


def test_decoder_options_the_caller_passes_decide_constants():
    assert to_dict('{"b": NaN}', parse_constant=lambda name: name) == {"b": "NaN"}


def test_a_decoder_class_the_caller_passes_is_used():
    class Wrapping(json.JSONDecoder):
        def decode(self, s):
            return {"custom": super().decode(s)}

    assert to_dict('{"a": 1}', cls=Wrapping) == {"custom": {"a": 1}}


@pytest.mark.parametrize("text", ['{"x": NaN}', _TOO_DEEP], ids=range(2))
def test_an_objects_own_json_text_is_decoded_by_json_loads(text):
    with pytest.raises(JSONDecodeError):
        _object_to_mapping_like(_SerializesTo(text))


def test_an_objects_own_valid_json_text_still_converts():
    assert _object_to_mapping_like(_SerializesTo('{"x": 1}')) == {"x": 1}
    assert to_dict(_SerializesTo('{"x": 1}')) == {"x": 1}
