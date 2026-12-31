# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""What the operations wait for, by `add_operation`'s three-valued `depends_on`.

These assert the SHAPE of what is built, not that a run completes: a
serialized fan completes fine, it is only slow.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from lionagi import Builder, Session
from lionagi._errors import OperationError


def _waits(builder: Builder) -> list[tuple]:
    return [operation.depends_on for operation in builder.get_graph()]


def test_empty_depends_on_builds_a_fan_not_a_chain():
    """`depends_on=[]` means explicitly-none: it waits for nothing, whatever came before."""
    builder = Builder("fan")
    workers = [
        builder.add_operation("operate", depends_on=[], instruction=f"w{i}") for i in range(5)
    ]
    # Positive control in the same graph: a sink that DOES declare dependencies
    # still gets them, so these assertions cannot pass on an empty graph.
    builder.add_operation("operate", depends_on=workers, instruction="sink")

    assert _waits(builder) == [(), (), (), (), (), tuple(workers)]


def test_a_dependency_given_as_text_makes_its_edge():
    builder = Builder("text")
    first = builder.add_operation("operate", instruction="one")
    builder.add_operation(
        "operate", depends_on=[str(first)], inherit_context=True, instruction="two"
    )

    second = builder.get_graph()[1]
    assert second.depends_on == (first,)
    assert second.inherit_context is True


@pytest.mark.asyncio
async def test_an_operation_waits_for_a_dependency_given_as_text():
    done = []
    free_ran = asyncio.Event()

    async def step_one(**_kw):
        await free_ran.wait()
        done.append("step_one")

    async def step_two(**_kw):
        done.append("step_two")

    async def free(**_kw):
        done.append("free")
        free_ran.set()

    session = Session()
    for function in (step_one, step_two, free):
        session.register_operation(function.__name__, function)
    builder = Builder("text")
    first = builder.add_operation("step_one", depends_on=[])
    builder.add_operation("step_two", depends_on=[str(first)])
    builder.add_operation("free", depends_on=[])

    # `step_one` ends only once `free` has run, so they run at the same time and `step_two` waits.
    await asyncio.wait_for(session.flow(builder.get_graph()), timeout=10)
    assert done == ["free", "step_one", "step_two"]


@pytest.mark.parametrize(
    "unknown",
    [
        pytest.param(lambda _first: ["first"], id="a-node-id-name"),
        pytest.param(lambda _first: [uuid4()], id="an-id-of-nothing"),
        pytest.param(
            lambda _first: [Builder("other").add_operation("operate")],
            id="another-builders-operation",
        ),
        pytest.param(lambda first: [first, "second"], id="one-known-one-not"),
    ],
)
def test_a_dependency_the_builder_does_not_know_is_refused(unknown):
    """Were it taken, the operation would run without waiting and nothing would say so."""
    builder = Builder("unknown")
    first = builder.add_operation("operate", node_id="first", instruction="one")

    with pytest.raises(OperationError, match="depends_on names no operation of this builder"):
        builder.add_operation("operate", depends_on=unknown(first), instruction="two")

    assert [operation.id for operation in builder.get_graph()] == [first]
    assert _waits(builder) == [()]
    assert builder.last_operation_id == first
    # The refused call changed nothing, so the next operation still chains onto the first.
    builder.add_operation("operate", instruction="two")
    assert _waits(builder) == [(), (first,)]


@pytest.mark.parametrize("form", [lambda first: first, str], ids=["as-returned", "as-text"])
def test_one_dependency_given_without_a_list_is_refused_as_that(form):
    builder = Builder("bare")
    first = builder.add_operation("operate", instruction="one")

    with pytest.raises(OperationError, match=rf"takes a list of ids, not one id: .*{first}"):
        builder.add_operation("operate", depends_on=form(first), instruction="two")
    assert [operation.id for operation in builder.get_graph()] == [first]


def test_none_depends_on_still_chains_onto_current_heads():
    """`None` chains onto the operation added before."""
    builder = Builder("chain")
    first = builder.add_operation("operate", depends_on=None, instruction="one")
    builder.add_operation("operate", depends_on=None, instruction="two")

    assert _waits(builder) == [(), (first,)]


def test_default_depends_on_is_none_and_still_chains():
    """An argument left out chains as `None` does."""
    builder = Builder("chain")
    first = builder.add_operation("operate", instruction="one")
    builder.add_operation("operate", instruction="two")

    assert _waits(builder) == [(), (first,)]


def test_empty_depends_on_does_not_disturb_the_heads_for_a_later_chainer():
    """After a fan, an `add_operation(depends_on=None)` chains onto the last operation only."""
    builder = Builder("mixed")
    builder.add_operation("operate", depends_on=[], instruction="a")
    b = builder.add_operation("operate", depends_on=[], instruction="b")
    builder.add_operation("operate", instruction="chained")

    assert _waits(builder) == [(), (), (b,)]


def test_inherit_context_with_empty_depends_on_records_no_primary_dependency():
    """`inherit_context` needs a dependency to inherit from; `[]` supplies none."""
    builder = Builder("inherit")
    builder.add_operation("operate", depends_on=[], inherit_context=True, instruction="w")
    (node,) = builder.get_graph()
    assert node.depends_on == ()
    assert node.inherit_context is False
