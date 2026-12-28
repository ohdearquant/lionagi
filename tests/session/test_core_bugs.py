# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for core bug fixes: InstructionContent serialization, and what a Branch keeps when it is saved and copied."""

from __future__ import annotations

from lionagi import Session
from lionagi.conversation._messages import _instruction_of
from lionagi.protocols.messages.instruction import InstructionContent

# InstructionContent dict response_format survives serialization


class TestResponseFormatSerialization:
    def test_dict_response_format_survives_round_trip(self):
        """A plain dict response_format must be present after to_dict → from_dict."""
        fmt = {"name": "str", "score": "float"}
        content = InstructionContent(instruction="test", response_format=fmt)
        serialized = content.to_dict()
        assert "response_format" in serialized, (
            "response_format must be serialized when it is a dict"
        )
        restored = InstructionContent.from_dict(serialized)
        assert restored.response_format == fmt

    def test_nested_dict_response_format_survives(self):
        """Nested dict values in response_format survive serialization."""
        fmt = {"result": {"value": "float", "label": "str"}, "confidence": "float"}
        content = InstructionContent(instruction="test", response_format=fmt)
        serialized = content.to_dict()
        assert serialized["response_format"] == fmt
        restored = InstructionContent.from_dict(serialized)
        assert restored.response_format == fmt

    def test_pydantic_class_response_format_excluded(self):
        """A Pydantic class reference for response_format is still excluded (not serializable)."""
        from pydantic import BaseModel

        class MyModel(BaseModel):
            x: int = 0

        content = InstructionContent(instruction="test", response_format=MyModel)
        serialized = content.to_dict()
        assert "response_format" not in serialized, "Pydantic class refs must be excluded"

    def test_none_response_format_excluded(self):
        """None response_format is excluded (sentinel)."""
        content = InstructionContent(instruction="test", response_format=None)
        serialized = content.to_dict()
        assert "response_format" not in serialized

    def test_non_response_format_fields_still_serialized(self):
        """Other fields like instruction and guidance are still serialized correctly."""
        fmt = {"answer": "str"}
        content = InstructionContent(instruction="hello", guidance="be brief", response_format=fmt)
        serialized = content.to_dict()
        assert serialized["instruction"] == "hello"
        assert serialized["guidance"] == "be brief"
        assert serialized["response_format"] == fmt

    def test_structure_still_excluded(self):
        """The structure field is still excluded even when response_format is a dict."""
        fmt = {"x": "int"}
        content = InstructionContent(instruction="test", response_format=fmt)
        serialized = content.to_dict()
        assert "structure" not in serialized
        assert "_structure_instance" not in serialized


# Observe by emitting agent role (RoleFilter)


# Branch / Session serialization and split regressions


class TestBranchStateRegressions:
    def test_restored_clone_can_be_reserialized(self):
        """A clone restored via from_dict must serialize again.

        The metadata serializer wrote clone_from as a dict; a restored clone
        keeps that dict, so re-serializing must be idempotent instead of
        dereferencing source.id on a dict.
        """
        import copy

        from lionagi import Branch

        s = Session()
        b = s.new_branch()
        b.msgs.add(_instruction_of(instruction="hi"))
        clone = s.split(b.id)

        d1 = clone.to_dict()
        restored = Branch.from_dict(copy.deepcopy(d1))
        # Previously raised AttributeError: 'dict' object has no attribute 'id'.
        d2 = restored.to_dict()
        assert d2["metadata"]["clone_from"] == d1["metadata"]["clone_from"]

    def test_from_dict_does_not_mutate_snapshot(self):
        """Branch.from_dict must not strip fields out of the caller's snapshot."""
        import copy

        from lionagi import Branch

        s = Session()
        b = s.new_branch()
        b.msgs.add(_instruction_of(instruction="hello"))
        snap = b.to_dict(include_log_config=True)
        before = copy.deepcopy(snap)

        Branch.from_dict(snap)

        assert snap == before  # reusable for a retry / second restoration
        assert "messages" in snap and "chat_model" in snap

    async def test_asplit_clones_under_message_lock(self, monkeypatch):
        """asplit must clone via aclone (holds the message snapshot lock), not
        the bare sync clone path that can race a concurrent message removal."""
        from lionagi import Branch

        s = Session()
        b = s.new_branch()
        b.msgs.add(_instruction_of(instruction="hi"))

        aclone_calls = 0
        real_aclone = Branch.aclone

        async def spy_aclone(self, sender=None):
            nonlocal aclone_calls
            aclone_calls += 1
            return await real_aclone(self, sender)

        monkeypatch.setattr(Branch, "aclone", spy_aclone)

        clone = await s.asplit(b.id)
        assert aclone_calls == 1
        assert clone.id != b.id
        assert len(clone.messages) == len(b.messages)
