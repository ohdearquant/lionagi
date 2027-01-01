# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A Builder: the operations it makes, and what each of them waits for."""

from uuid import uuid4

import pytest

from lionagi import Branch, Builder
from lionagi._errors import OperationError

LEFT_OUT = object()


def _built(*waits, **given):
    """A builder with an operation for each of `waits`, which are places in it and may be text."""
    builder, graph = Builder(), None
    for wait in waits:
        graph = builder.get_graph()
        if wait is not None and wait is not LEFT_OUT:
            ids = [graph[int(place)].id for place in wait]
            wait = [
                str(id) if isinstance(at, str) else id for at, id in zip(wait, ids, strict=True)
            ]
        depends_on = {} if wait is LEFT_OUT else {"depends_on": wait}
        builder.add_operation("operate", **depends_on, **given)
    return builder


def _waits(builder):
    graph = builder.get_graph()
    at = {operation.id: place for place, operation in enumerate(graph)}
    return [[at[id] for id in operation.depends_on] for operation in graph]


def test_an_operation_is_what_was_given_and_the_graph_is_the_list_of_the_builder():
    builder, branch = Builder("mine"), Branch()
    graph = builder.get_graph()
    assert (builder.name, graph, builder.last_operation_id) == ("mine", [], None)
    assert Builder().name == "flow"

    def when(results, context):
        return True

    first = builder.add_operation(
        "chat", node_id="first", branch=branch, when=when, is_gate=True, instruction="hi"
    )
    second = builder.add_operation("chat", branch=str(branch.id))
    assert graph is builder.get_graph() and [one.id for one in graph] == [first, second]
    assert builder.last_operation_id == second
    one, two = graph
    assert (one.operation, one.name, one.parameters) == ("chat", "first", {"instruction": "hi"})
    assert (one.when, one.is_gate, one.inherit_context) == (when, True, False)
    assert (two.name, two.parameters, two.when, two.is_gate) == (None, {}, None, False)
    assert one.branch_id == two.branch_id == branch.id


@pytest.mark.parametrize(
    "given, waits",
    [
        ([LEFT_OUT, LEFT_OUT, None], [[], [0], [1]]),  # a chain
        ([[], [], [], [0, 1, 2]], [[], [], [], [0, 1, 2]]),  # a fan, and what joins it
        ([[], [], LEFT_OUT], [[], [], [1]]),  # the one before, and not the others of the fan
        ([[], [], [1, 0], ["0", "1"]], [[], [], [1, 0], [0, 1]]),  # in the order given
        ([[], [0, "0", 0]], [[], [0]]),
    ],
)
def test_what_an_operation_waits_for(given, waits):
    assert _waits(_built(*given)) == waits


def test_a_conversation_is_inherited_where_there_is_one_to_wait_for():
    graph = _built(LEFT_OUT, [], [0], LEFT_OUT, inherit_context=True).get_graph()
    assert [one.inherit_context for one in graph] == [False, False, True, True]


@pytest.mark.parametrize(
    "wrong, match",
    [
        (lambda first: ["first"], "names no operation of this builder: first"),  # its name
        (lambda first: [uuid4()], "names no operation of this builder"),
        (lambda first: [Builder().add_operation("operate")], "names no operation of this builder"),
        (lambda first: [first, "second"], "names no operation of this builder: second"),
        (lambda first: first, "takes a list of ids, not one id: write .'{first}'."),
        (str, "takes a list of ids, not one id: write .'{first}'."),
        (lambda first: "first", "takes a list of ids, not one id: write .'first'."),
    ],
)
def test_a_dependency_it_cannot_take_is_refused_and_nothing_is_added(wrong, match):
    """Were it taken, the operation would run without waiting and nothing would say so."""
    builder = Builder()
    first = builder.add_operation("operate", node_id="first")
    with pytest.raises(OperationError, match=match.format(first=first)):
        builder.add_operation("operate", depends_on=wrong(first))
    assert builder.last_operation_id == first and _waits(builder) == [[]]
    builder.add_operation("operate")
    assert _waits(builder) == [[], [0]]
