# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Builder."""

from lionagi import Builder


class TestBuilderBasics:
    """Test basic builder initialization and operation addition."""

    def test_builder_initialization(self):
        """Test Builder initialization."""
        builder = Builder()
        assert builder.name == "DynamicGraph"
        assert builder.get_graph() == []
        assert builder.last_operation_id is None

    def test_builder_initialization_with_name(self):
        """Test builder initialization with custom name."""
        builder = Builder(name="CustomGraph")
        assert builder.name == "CustomGraph"

    def test_add_operation_basic(self):
        """Test adding a basic operation."""
        builder = Builder()
        node_id = builder.add_operation(operation="chat", instruction="Hello world")

        assert node_id is not None
        assert builder.last_operation_id == node_id

        # Verify operation was added
        (node,) = builder.get_graph()
        assert node.id == node_id
        assert node.operation == "chat"
        assert node.parameters["instruction"] == "Hello world"

    def test_add_operation_with_reference_id(self):
        """`node_id` is the operation's name, by which it is found."""
        builder = Builder()
        node_id = builder.add_operation(operation="chat", node_id="ref_1", instruction="Test")

        (node,) = builder.get_graph()
        assert node.name == "ref_1"
        assert [op.id for op in builder.get_graph() if op.name == "ref_1"] == [node_id]

    def test_add_operation_with_branch(self):
        """Test adding operation with branch ID."""
        builder = Builder()
        branch_id = "12345678-1234-5678-1234-567812345678"
        builder.add_operation(operation="chat", branch=branch_id, instruction="Test")

        (node,) = builder.get_graph()
        assert str(node.branch_id) == branch_id


class TestBuilderDependencies:
    """Test operation dependencies."""

    def test_add_operation_with_dependencies(self):
        """Test adding operation with explicit dependencies."""
        builder = Builder()

        # Add first operation
        op1_id = builder.add_operation(operation="chat", instruction="First")

        # Add second operation depending on first
        builder.add_operation(operation="operate", depends_on=[op1_id], instruction="Second")

        assert [op.depends_on for op in builder.get_graph()] == [(), (op1_id,)]

    def test_inherit_context(self):
        """Test context inheritance from dependencies."""
        builder = Builder()

        op1_id = builder.add_operation(operation="chat", instruction="First")
        builder.add_operation(
            operation="chat",
            depends_on=[op1_id],
            inherit_context=True,
            instruction="Second",
        )

        node = builder.get_graph()[1]
        assert node.inherit_context is True
        assert node.depends_on[0] == op1_id

    def test_the_conversation_inherited_is_that_of_the_first_listed(self):
        builder = Builder()

        id1 = builder.add_operation(operation="chat", instruction="First")
        id2 = builder.add_operation(operation="chat", instruction="Second")
        builder.add_operation(
            operation="operate",
            depends_on=[id2, id1],
            inherit_context=True,
            instruction="Join",
        )

        node = builder.get_graph()[2]
        assert node.inherit_context is True
        assert node.depends_on == (id2, id1)


class TestBuilderState:
    """Test what the builder gives a flow."""

    def test_get_graph(self):
        """The graph is the builder's own list: what is added later is in it."""
        builder = Builder()

        builder.add_operation(operation="chat", instruction="Test")

        graph = builder.get_graph()
        assert graph is builder.get_graph()
        assert len(graph) == 1

        later = builder.add_operation(operation="chat", instruction="Later")
        assert [op.id for op in graph][1:] == [later]
