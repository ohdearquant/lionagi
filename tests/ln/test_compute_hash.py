# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What compute_hash gives for each kind of content."""

from __future__ import annotations

import hashlib
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest

from lionagi.ln import compute_hash
from lionagi.protocols.generic import element as element_mod
from lionagi.protocols.graph import node as node_mod
from lionagi.protocols.graph.node import Node


def _content_hash(content):
    """compute_hash with None as a value."""
    return compute_hash(content, none_as_valid=True)


class TestComputeContentHash:
    """compute_hash input variants and determinism."""

    def test_none_content(self):
        result = _content_hash(None)
        expected = hashlib.sha256(b"null").hexdigest()
        assert result == expected

    def test_string_content(self):
        result = _content_hash("hello")
        expected = hashlib.sha256(b"hello").hexdigest()
        assert result == expected

    def test_empty_string_content(self):
        result = _content_hash("")
        expected = hashlib.sha256(b"").hexdigest()
        assert result == expected

    def test_bytes_content(self):
        data = b"\x00\x01\x02"
        result = _content_hash(data)
        expected = hashlib.sha256(data).hexdigest()
        assert result == expected

    def test_dict_content_deterministic(self):
        """Dict content produces a valid hash."""
        content = {"b": 2, "a": 1}
        result = _content_hash(content)
        assert isinstance(result, str)
        assert len(result) == 64

    def test_dict_content_sort_keys(self):
        """Dict ordering does not affect the hash due to sort_keys=True."""
        h1 = _content_hash({"z": 1, "a": 2})
        h2 = _content_hash({"a": 2, "z": 1})
        assert h1 == h2

    def test_list_content(self):
        content = [1, 2, 3]
        result = _content_hash(content)
        assert isinstance(result, str)
        assert len(result) == 64

    def test_nested_dict_content(self):
        content = {"outer": {"inner": [1, 2]}}
        result = _content_hash(content)
        assert isinstance(result, str)
        assert len(result) == 64

    def test_integer_content(self):
        """Integers are JSON-serializable."""
        result = _content_hash(42)
        assert isinstance(result, str)
        assert len(result) == 64

    def test_determinism_same_content(self):
        """Same content always produces the same hash."""
        a = _content_hash({"key": "value"})
        b = _content_hash({"key": "value"})
        assert a == b

    def test_different_content_different_hash(self):
        a = _content_hash("alpha")
        b = _content_hash("beta")
        assert a != b

    def test_hash_is_64_char_hex(self):
        """SHA-256 hex digest is always 64 characters."""
        result = _content_hash("anything")
        assert len(result) == 64
        assert all(c in "0123456789abcdef" for c in result)


class TestEdgeCases:
    """Boundary conditions and unusual inputs."""

    def test_content_hash_empty_dict(self):
        result = _content_hash({})
        assert isinstance(result, str)
        assert len(result) == 64

    def test_content_hash_empty_list(self):
        result = _content_hash([])
        assert isinstance(result, str)
        assert len(result) == 64

    def test_content_hash_boolean(self):
        h_true = _content_hash(True)
        h_false = _content_hash(False)
        assert h_true != h_false

    def test_content_hash_float(self):
        result = _content_hash(3.14)
        assert isinstance(result, str)
        assert len(result) == 64
