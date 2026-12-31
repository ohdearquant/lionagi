# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Invariant/property tests for a core primitive: Element.

It sits on every hot path (message history, the operations of a flow) and keeps attracting
performance cleanups -- a linear scan swapped for a dict lookup, a computed view cached -- that
look behavior-preserving in isolation. The actual contracts here (exact serialization
round-tripping) are enforced by convention across many call sites, not a single invariant
check, so a cleanup that quietly breaks one ships green and is only caught
downstream.

Every assertion pins CURRENT, empirically observed behavior, including
footguns like the int64 bound of two modes -- it is not aspirational.
Update the test and this docstring together if a contract deliberately
changes.
"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError as PydanticValidationError

from lionagi._class_registry import LION_CLASS_REGISTRY
from lionagi._errors import ItemNotFoundError
from lionagi.protocols.generic.element import Element
from lionagi.protocols.graph.node import Node


class Item(Element):
    value: int = 0


class MyNode(Node):
    """Named Node subclass so it self-registers in LION_CLASS_REGISTRY,
    letting the polymorphic-dispatch test resolve by registry lookup instead
    of depending on the test module's own import path."""


# 1. Element.to_dict / from_dict roundtrips


class TestElementToDictRoundtrip:
    @pytest.mark.parametrize("mode", ["python", "json", "db"])
    def test_roundtrip_preserves_identity_fields(self, mode):
        el = Item(value=42, metadata={"tag": "x"})
        dumped = el.to_dict(mode=mode)
        restored = Item.from_dict(dumped)
        assert restored.id == el.id
        assert restored.created_at == pytest.approx(el.created_at)
        assert restored.value == el.value
        assert restored.metadata.get("tag") == "x"

    def test_json_mode_is_json_dumps_able(self):
        el = Item(value=7)
        dumped = el.to_dict(mode="json")
        s = json.dumps(dumped)  # must survive the stdlib encoder, no custom default needed
        assert json.loads(s)["value"] == 7

    def test_db_mode_renames_metadata_key(self):
        el = Item(value=1, metadata={"a": 1})
        dumped = el.to_dict(mode="db")
        assert "metadata" not in dumped
        assert "node_metadata" in dumped
        assert dumped["node_metadata"]["a"] == 1

        restored = Item.from_dict(dumped)
        assert restored.metadata["a"] == 1
        assert restored.id == el.id

    def test_unsupported_mode_raises_value_error(self):
        el = Item()
        with pytest.raises(ValueError):
            el.to_dict(mode="xml")

    def test_unknown_field_rejected_extra_forbid(self):
        """Element.model_config sets extra='forbid' — a payload carrying a
        field the model doesn't declare must fail validation, not silently
        drop the field."""
        el = Item(value=1)
        dumped = el.to_dict(mode="python")
        dumped["totally_unexpected_field"] = "nope"
        with pytest.raises(PydanticValidationError):
            Item.from_dict(dumped)

    def test_element_from_dict_dispatches_to_the_concrete_subclass(self):
        """Element.from_dict (called on the BASE class) resolves the
        `lion_class` recorded in metadata via LION_CLASS_REGISTRY and
        delegates to the concrete subclass's own from_dict/model_validate —
        it does not just construct a bare Element."""
        node = MyNode(content={"a": 1})
        assert MyNode.class_name(full=True) in LION_CLASS_REGISTRY

        dumped = node.to_dict(mode="python")
        restored = Element.from_dict(dumped)

        assert type(restored) is MyNode
        assert restored.id == node.id
        assert restored.content == {"a": 1}

    def test_json_and_db_modes_reject_ints_outside_int64_range(self):
        """mode='python' serializes metadata via plain model_dump and
        tolerates arbitrary-precision Python ints. mode='json' and mode='db'
        both route through json_dumps, which only accepts 64-bit integers —
        a value one below int64-min raises TypeError in those two modes but
        not in 'python'. This asymmetry is a real, currently-shipping
        limitation of Element serialization worth pinning explicitly."""
        below_int64_min = -(2**63) - 1
        el = Item(value=1, metadata={"a": below_int64_min})

        dumped = el.to_dict(mode="python")
        assert dumped["metadata"]["a"] == below_int64_min

        with pytest.raises(TypeError):
            el.to_dict(mode="json")
        with pytest.raises(TypeError):
            el.to_dict(mode="db")

    @given(
        value=st.integers(min_value=-10_000, max_value=10_000),
        meta=st.dictionaries(
            st.text(
                min_size=1,
                max_size=8,
                alphabet=st.characters(whitelist_categories=("Ll", "Lu")),
            ),
            # bounded to the int64 range: mode="json"/"db" route through
            # json_dumps, which rejects wider ints (see
            # test_json_and_db_modes_reject_ints_outside_int64_range below).
            # An unbounded strategy here would fail on that orthogonal
            # limitation instead of exercising the roundtrip contract.
            st.integers(min_value=-(2**63), max_value=2**63 - 1),
            max_size=5,
        ),
    )
    @settings(max_examples=30)
    def test_roundtrip_property_arbitrary_values_and_metadata(self, value, meta):
        el = Item(value=value, metadata=dict(meta))
        for mode in ("python", "json", "db"):
            dumped = el.to_dict(mode=mode)
            restored = Item.from_dict(dumped)
            assert restored.id == el.id
            assert restored.value == value
            for k, v in meta.items():
                assert restored.metadata.get(k) == v
