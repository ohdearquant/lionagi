# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The settings layer merge: mappings key by key, two lists one after the other, anything else replaced;
and a source is recorded for every part of the value it builds."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from lionagi.settings import merge_settings_layers

_CASES: dict[str, list[dict[str, Any]]] = {
    "nested-mappings": [
        {"a": {"b": 1, "c": {"d": 2}}},
        {"a": {"c": {"e": 3}, "f": 4}},
    ],
    "list-plus-list": [{"x": [1, 2], "y": {"z": ["p"]}}, {"x": [3], "y": {"z": ["q", "r"]}}],
    "mapping-against-scalar": [{"a": {"b": 1}}, {"a": 5}],
    "scalar-against-mapping": [{"a": 5}, {"a": {"b": 1}}],
    "list-against-mapping": [{"a": [1]}, {"a": {"b": 1}}],
    "mapping-against-list": [{"a": {"b": 1}}, {"a": [1]}],
    "list-against-scalar": [{"a": [1, 2]}, {"a": "one"}],
    "none-replaces-a-mapping": [{"a": {"b": 1}}, {"a": None}],
    "a-mapping-replaces-none": [{"a": None}, {"a": {"b": 1}}],
    "none-replaces-a-list": [{"a": [1]}, {"a": None}],
    "three-layers": [
        {"a": {"b": [1]}, "k": "global"},
        {"a": {"b": [2], "c": True}},
        {"a": {"b": [3], "c": None}, "k": "project"},
    ],
    "empty-layers": [{}, {"a": 1}, {}],
}


def _plain_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, new in over.items():
        old = out.get(key)
        if isinstance(old, dict) and isinstance(new, dict):
            out[key] = _plain_merge(old, new)
        elif isinstance(old, list) and isinstance(new, list):
            out[key] = [*old, *new]
        else:
            out[key] = new
    return out


def _layers(case: str) -> list[tuple[Path, Any]]:
    return [(Path(f"layer-{i}.yaml"), layer) for i, layer in enumerate(copy.deepcopy(_CASES[case]))]


def _assert_sources_fit(value: Any, sources: Any, files: set[str]) -> None:
    """The record has the value's shape, and every leaf names one of the layer files."""
    if isinstance(value, dict):
        assert isinstance(sources, dict) and sources.keys() == value.keys()
        for key, item in value.items():
            _assert_sources_fit(item, sources[key], files)
    elif isinstance(value, list):
        assert isinstance(sources, list) and len(sources) == len(value)
        assert set(sources) <= files
    else:
        assert sources in files


@pytest.mark.parametrize("case", list(_CASES))
def test_the_layer_merge_follows_its_rules(case: str) -> None:
    expected: dict[str, Any] = {}
    for layer in copy.deepcopy(_CASES[case]):
        expected = _plain_merge(expected, layer)

    merged, _sources = merge_settings_layers(_layers(case))

    assert merged == expected


@pytest.mark.parametrize("case", list(_CASES))
def test_the_layer_merge_records_a_source_for_every_part(case: str) -> None:
    layers = _layers(case)

    merged, sources = merge_settings_layers(layers)

    _assert_sources_fit(merged, sources, {str(path) for path, _layer in layers})


def test_each_list_element_names_the_layer_it_came_from() -> None:
    merged, sources = merge_settings_layers(_layers("three-layers"))

    assert merged["a"]["b"] == [1, 2, 3]
    assert sources["a"]["b"] == ["layer-0.yaml", "layer-1.yaml", "layer-2.yaml"]
    assert sources["a"]["c"] == "layer-2.yaml"
    assert sources["k"] == "layer-2.yaml"
