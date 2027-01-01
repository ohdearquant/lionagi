# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An operation of a flow whose task is given as ``instruct`` is given what any other one is."""

import json

import pytest

from lionagi.operations.fields import Instruct
from lionagi.operations.flow import DependencyAwareExecutor
from lionagi.operations.node import create_operation
from lionagi.protocols.graph.edge import Edge
from lionagi.protocols.graph.graph import Graph
from lionagi.session.session import Session
from lionagi.testing import TestBranch

TASK = {"instruction": "write the summary", "context": {"audience": "children"}}


def _steer():
    """One each time: a flow marks in it which operation was told."""
    return {"operator_messages": [{"ts": 1.0, "text": "in Rust"}]}


def _form(as_dict):
    return dict(TASK) if as_dict else Instruct(**TASK)


@pytest.mark.parametrize("as_dict", [True, False])
@pytest.mark.parametrize("operation", ["operate", "ReAct"])
async def test_an_instruct_is_sent_with_the_results_before_it(operation, as_dict):
    answer = json.dumps({"analysis": "done", "extension_needed": False, "answer": "done"})
    first = TestBranch.from_text("forty-two", name="first")
    then = TestBranch.from_text([answer] * 4, name="then")
    session = Session()
    session.include_branches([first, then])
    session.default_branch = first
    instruct = _form(as_dict)
    given = {"instruct": instruct}
    if operation == "ReAct":
        given["extension_allowed"] = False
    one = create_operation("operate", parameters={"instruction": "measure it"})
    two = create_operation(operation, parameters=given)
    one.branch_id, two.branch_id = first.id, then.id
    graph = Graph()
    graph.add_node(one)
    graph.add_node(two)
    graph.add_edge(Edge(head=one.id, tail=two.id))

    await session.flow(graph, context={"shared": "by all", **_steer()})

    sent = json.dumps(TestBranch.calls(then)[0].payload)
    for said in ("write the summary", "children", "forty-two", "by all"):
        assert said in sent, said
    # the one operator message is given to the first operation that starts
    assert "in Rust" in json.dumps(TestBranch.calls(first)[0].payload)
    kept = instruct if as_dict else {name: getattr(instruct, name) for name in TASK}
    assert kept == TASK


@pytest.mark.parametrize("as_dict", [True, False])
async def test_an_operator_message_is_put_before_the_task_of_an_instruct(as_dict):
    branch = TestBranch.from_text("done", name="only")
    session = Session()
    session.include_branches(branch)
    session.default_branch = branch
    only = create_operation("operate", parameters={"instruct": _form(as_dict)})
    only.branch_id = branch.id
    graph = Graph()
    graph.add_node(only)

    await session.flow(graph, context=_steer())

    sent = TestBranch.calls(branch)[0].last_user_message
    assert sent.index("in Rust") < sent.index("write the summary")


def test_what_is_given_beside_an_instruct_stays_and_another_operation_is_left_alone():
    session, graph = Session(), Graph()
    beside = create_operation(
        "operate", parameters={"instruct": dict(TASK), "instruction": "this", "context": {"k": 1}}
    )
    other = create_operation("my_own", parameters={"instruct": dict(TASK)})
    graph.add_node(beside)
    graph.add_node(other)
    executor = DependencyAwareExecutor(session=session, graph=graph)
    executor._prepare_operation(beside)
    executor._prepare_operation(other)
    assert beside.parameters["instruction"] == "this"
    assert beside.parameters["context"] == {"k": 1}
    assert other.parameters == {"instruct": TASK}
