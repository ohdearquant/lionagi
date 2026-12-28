# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""What reads JSON through ``json_loads`` refuses a document with a non-finite number."""

from __future__ import annotations

import json

import pytest

from lionagi.libs.schema.minimal_yaml import minimal_yaml
from lionagi.protocols.generic.element import Element
from lionagi.protocols.graph.node import Node


@pytest.mark.parametrize("consumer", ("element", "minimal-yaml"))
@pytest.mark.parametrize("token", ("NaN", "Infinity", "-Infinity", "1e999"))
def test_native_json_consumers_keep_refusing_non_finite_documents(consumer, token):
    with pytest.raises(json.JSONDecodeError):
        if consumer == "element":
            Element.from_json('{"metadata":{"value":' + token + "}}")
        else:
            minimal_yaml('{"value":' + token + "}")


@pytest.mark.parametrize("token", ("NaN", "Infinity", "-Infinity", "1e999"))
def test_node_embedding_keeps_its_invalid_string_error_for_non_finite_json(token):
    with pytest.raises(ValueError, match="Invalid embedding string"):
        Node(embedding="[" + token + "]")
