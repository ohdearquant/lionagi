# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A ``TestBranch`` answers from its script and records the calls it was asked."""

from __future__ import annotations

from lionagi.testing import (
    TestBranch,
)


class TestBranchIntegration:
    async def test_text_response_via_chat(self):
        branch = TestBranch.from_text("hello back")
        result = await branch.chat("hi")
        assert result == "hello back"

    async def test_sequence_of_responses(self):
        branch = TestBranch.from_text(["one", "two", "three"])
        r1 = await branch.chat("a")
        r2 = await branch.chat("b")
        r3 = await branch.chat("c")
        assert (r1, r2, r3) == ("one", "two", "three")

    async def test_calls_inspectable_via_helper(self):
        branch = TestBranch.from_text("ok")
        await branch.chat("the question")
        calls = TestBranch.calls(branch)
        assert len(calls) == 1
        # branch.chat wraps the user text with an "Instruction:" prefix;
        # asserting on `in` is the right granularity for tests.
        assert "the question" in calls[0].last_user_message
