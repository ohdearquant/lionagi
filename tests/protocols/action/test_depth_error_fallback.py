# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Only known depth and bytearray errors trigger the arguments fallback."""

import json

import pytest

from lionagi.conversation._tools import FunctionCalling
from lionagi.ln import json_dumps
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.generic import element


def sample_tool(value: str) -> str:
    """Return the given value."""
    return value


def _call():
    return FunctionCalling(func_tool=Tool(func_callable=sample_tool), arguments={"value": "ok"})


def _inject_first_serializer_error(monkeypatch, call, error):
    original = element.json_dumps
    call_id = str(call.id)
    attempts = []

    def controlled_dumps(obj, *args, **kwargs):
        if obj.get("id") == call_id:
            attempts.append(obj)
            if len(attempts) == 1:
                raise error
        return original(obj, *args, **kwargs)

    monkeypatch.setattr(element, "json_dumps", controlled_dumps)
    return attempts


class _OtherTypeError(TypeError):
    pass


@pytest.mark.parametrize(
    "error",
    [
        TypeError("different serializer: Recursion limit reached while processing input"),
        TypeError("Recursion limit reached", "extra context"),
        _OtherTypeError("Recursion limit reached"),
        TypeError("unsupported serializer payload"),
        TypeError("Type is not JSON serializable: bytearray subclass"),
        TypeError("Type is not JSON serializable: bytearray", "extra context"),
        _OtherTypeError("Type is not JSON serializable: bytearray"),
    ],
    ids=[
        "embedded-message",
        "extra-argument",
        "subclass",
        "unrelated",
        "bytearray-suffix",
        "bytearray-extra-argument",
        "bytearray-subclass",
    ],
)
def test_other_type_errors_propagate(monkeypatch, error):
    call = _call()
    attempts = _inject_first_serializer_error(monkeypatch, call, error)

    with pytest.raises(TypeError) as caught:
        call.to_dict(mode="json")

    assert caught.value is error
    assert len(attempts) == 1
    assert attempts[0]["arguments"] == {"value": "ok"}


@pytest.mark.parametrize("error", [TypeError("Recursion limit reached"), RecursionError()])
def test_measured_depth_errors_take_existing_fallback(monkeypatch, error):
    call = _call()
    attempts = _inject_first_serializer_error(monkeypatch, call, error)

    assert _call().to_dict(mode="json")["arguments"] == {"value": "ok"}
    assert attempts == []

    result = call.to_dict(mode="json")

    assert len(attempts) == 2
    assert attempts[0]["arguments"] == {"value": "ok"}
    assert attempts[1]["arguments"] == {}
    assert result["arguments"] == "<arguments too deeply nested>"
    assert call.arguments == {"value": "ok"}


@pytest.mark.parametrize("shape", ["deep", "cycle"])
@pytest.mark.usefixtures("no_collection")
def test_the_depth_error_of_json_dumps_has_the_expected_exact_signature(shape):
    if shape == "deep":
        value = "leaf"
        for _ in range(10_000):
            value = [value]
    else:
        value = []
        value.append(value)

    with pytest.raises(TypeError) as caught:
        json_dumps(value)

    assert type(caught.value) is TypeError
    assert caught.value.args == ("Recursion limit reached",)


def test_bytearray_omission_matches_the_installed_event_serializer():
    call = _call()
    payload = bytearray(b"private-sample")
    call.arguments["value"] = [payload]

    # Follow the exact event serialization path before FunctionCalling handles the error.
    with pytest.raises(TypeError) as caught:
        super(FunctionCalling, call).to_dict(mode="json")
    assert type(caught.value) is TypeError
    assert caught.value.args == ("Type is not JSON serializable: bytearray",)

    for mode in ("json", "db"):
        saved = call.to_dict(mode=mode)
        assert saved["arguments"] == "<unserializable>"
        assert "private-sample" not in json.dumps(saved)
    assert call.to_dict()["arguments"]["value"][0] is payload


def test_bytearray_outside_arguments_still_raises():
    call = _call()
    call.metadata["attachment"] = bytearray(b"a")
    with pytest.raises(TypeError, match="bytearray"):
        call.to_dict(mode="json")
