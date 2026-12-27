# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for Session multi-branch orchestration, branch management, and mail system."""

from unittest.mock import AsyncMock

import pytest

from lionagi._errors import ItemNotFoundError
from lionagi.operations.node import Operation
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.graph.edge import Edge
from lionagi.protocols.graph.graph import Graph
from lionagi.protocols.messages import Instruction
from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch
from lionagi.session.session import Session


def make_mock_branch(name: str = "TestBranch") -> Branch:
    return Branch(user="test_user", name=name, chat_model=lambda view: "mocked_response")


# 1. Basic Flow Execution Tests


class TestBranchManagement:
    def test_session_initialization_with_default_branch(self):
        session = Session()

        assert session.default_branch is not None
        assert session.default_branch in session.branches
        assert len(session.branches) == 1

    def test_session_initialization_with_custom_branch(self):
        custom_branch = make_mock_branch("CustomBranch")
        session = Session()
        session.include_branches(custom_branch)

        assert custom_branch in session.branches
        assert len(session.branches) >= 2

    def test_include_branches_single(self):
        session = Session()
        initial_count = len(session.branches)

        branch = make_mock_branch("NewBranch")
        session.include_branches(branch)

        assert branch in session.branches
        assert len(session.branches) == initial_count + 1
        assert branch.user == session.id

    def test_include_branches_multiple(self):
        session = Session()
        initial_count = len(session.branches)

        branches = [make_mock_branch(f"Branch{i}") for i in range(3)]
        session.include_branches(branches)

        assert all(b in session.branches for b in branches)
        assert len(session.branches) == initial_count + 3

    def test_include_branches_idempotent(self):
        session = Session()
        branch = make_mock_branch("TestBranch")

        session.include_branches(branch)
        initial_count = len(session.branches)

        session.include_branches(branch)

        assert len(session.branches) == initial_count

    def test_get_branch_by_id(self):
        session = Session()
        branch = make_mock_branch("TestBranch")
        session.include_branches(branch)

        retrieved = session.get_branch(branch.id)

        assert retrieved is branch
        assert retrieved.id == branch.id

    def test_get_branch_by_name(self):
        session = Session()
        branch = make_mock_branch("UniqueNameBranch")
        session.include_branches(branch)

        retrieved = session.get_branch("UniqueNameBranch")

        assert retrieved is branch
        assert retrieved.name == "UniqueNameBranch"

    def test_get_branch_not_found_raises_error(self):
        session = Session()

        with pytest.raises(ItemNotFoundError):
            session.get_branch("nonexistent")

    def test_get_branch_with_default_value(self):
        session = Session()

        default_value = "default"
        result = session.get_branch("nonexistent", default_value)

        assert result == default_value

    def test_remove_branch(self):
        session = Session()
        branch = make_mock_branch("RemoveBranch")
        session.include_branches(branch)

        assert branch in session.branches

        session.remove_branch(branch.id)

        assert branch not in session.branches

    def test_remove_branch_updates_default_branch(self):
        session = Session()
        branch1 = make_mock_branch("Branch1")
        branch2 = make_mock_branch("Branch2")
        session.include_branches([branch1, branch2])

        session.change_default_branch(branch1)
        assert session.default_branch is branch1

        session.remove_branch(branch1.id)

        assert session.default_branch is not branch1
        assert session.default_branch in session.branches

    def test_change_default_branch(self):
        session = Session()
        branch1 = make_mock_branch("Branch1")
        branch2 = make_mock_branch("Branch2")
        session.include_branches([branch1, branch2])

        initial_default = session.default_branch
        session.change_default_branch(branch2)

        assert session.default_branch is branch2
        assert session.default_branch is not initial_default

    def test_new_branch_creates_and_includes(self):
        session = Session()
        initial_count = len(session.branches)

        new_branch = session.new_branch(name="NewBranch")

        assert new_branch in session.branches
        assert new_branch.name == "NewBranch"
        assert len(session.branches) == initial_count + 1

    def test_new_branch_with_custom_imodel(self):
        session = Session()

        custom_model = iModel(provider="openai", model="gpt-4o", api_key="test")
        new_branch = session.new_branch(name="CustomModelBranch", chat_model=custom_model)

        assert new_branch.chat_model.model_name == "gpt-4o"

    def test_new_branch_as_default(self):
        session = Session()
        old_default = session.default_branch

        new_branch = session.new_branch(name="NewDefaultBranch", as_default_branch=True)

        assert session.default_branch is new_branch
        assert session.default_branch is not old_default

    def test_split_branch_preserves_messages(self):
        session = Session()
        branch = make_mock_branch("OriginalBranch")
        session.include_branches(branch)

        msg = Instruction(
            content={"instruction": "Test message"},
            sender=branch.user,
            recipient=branch.id,
        )
        branch.messages.include(msg)

        cloned_branch = session.split(branch.id)

        assert cloned_branch in session.branches
        assert len(cloned_branch.messages) == len(branch.messages)
        assert cloned_branch.id != branch.id

    def test_split_branch_clones_tools(self):
        session = Session()
        branch = make_mock_branch("OriginalBranch")

        def test_tool(x: int) -> int:
            return x * 2

        branch.register_tools(test_tool)
        session.include_branches(branch)

        cloned_branch = session.split(branch.id)

        assert "test_tool" in cloned_branch.tools

    @pytest.mark.asyncio
    async def test_asplit_branch(self):
        session = Session()
        branch = make_mock_branch("AsyncSplitBranch")
        session.include_branches(branch)

        cloned_branch = await session.asplit(branch.id)

        assert cloned_branch in session.branches
        assert cloned_branch.id != branch.id

    def test_iterate_over_branches(self):
        session = Session()
        branches = [make_mock_branch(f"Branch{i}") for i in range(3)]
        session.include_branches(branches)

        branch_list = list(session.branches)

        assert len(branch_list) >= 3
        assert all(b in branch_list for b in branches)


# 3. Edge Cases and Error Handling
