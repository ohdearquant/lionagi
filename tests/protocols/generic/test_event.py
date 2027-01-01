# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An Execution: what it holds, how it reads and what of it is written."""

import pytest

from lionagi.ln.types import Unset
from lionagi.protocols.generic.event import EventStatus, Execution


class Held:
    def __init__(self):
        self.text = "x"


class Opaque:
    __slots__ = ()


def test_a_new_execution_is_pending_and_has_nothing():
    made = Execution()
    assert (made.status, made.response, made.error) == (EventStatus.PENDING, None, None)
    assert made.duration is Unset and made.retryable is Unset
    assert str(made) == (
        "Execution(status=pending, duration=<unset>, response=None, error=None, retryable=<unset>)"
    )
    assert made.to_dict() == {
        "status": "pending",
        "duration": None,
        "response": None,
        "error": None,
        "retryable": None,
    }


@pytest.mark.parametrize("retryable", [True, False])
def test_what_it_is_given_is_read_and_written(retryable):
    made = Execution(1.5, "data", EventStatus.FAILED, "why", retryable)
    assert str(made) == (
        f"Execution(status=failed, duration=1.5, response=data, error=why, retryable={retryable})"
    )
    assert made.to_dict() == {
        "status": "failed",
        "duration": 1.5,
        "response": "data",
        "error": "why",
        "retryable": retryable,
    }


@pytest.mark.parametrize(
    ("response", "written"),
    [
        ({"a": [1]}, {"a": [1]}),
        (Held(), {"text": "x"}),
        (Opaque(), "<unserializable>"),
    ],
    ids=["data", "object", "no-data"],
)
def test_a_response_is_written_as_data(response, written):
    assert Execution(response=response).to_dict()["response"] == written


# errors


def test_errors_are_gathered_in_one_group_up_to_a_hundred():
    made = Execution(error="a text, which the first error replaces")
    errors = [ValueError(str(n)) for n in range(101)]
    made.add_error(errors[0])
    assert made.error is errors[0]
    for error in errors[1:]:
        made.add_error(error)
    assert type(made.error) is ExceptionGroup and made.error.message == "multiple errors"
    assert made.error.exceptions == tuple(errors[:100])

    fresh = Execution()
    fresh.add_error(errors[0])
    assert fresh.error is errors[0]


def test_an_error_is_written_as_its_name_and_its_message():
    inner = ExceptionGroup("inner", [ValueError("deep")])
    outer = ExceptionGroup("outer", [inner, TypeError("shallow"), inner])
    of_inner = {
        "error": "ExceptionGroup",
        "message": "inner (1 sub-exception)",
        "exceptions": [{"error": "ValueError", "message": "deep"}],
    }
    assert Execution(error=TypeError("shallow")).to_dict()["error"] == {
        "error": "TypeError",
        "message": "shallow",
    }
    assert Execution(error=outer).to_dict()["error"] == {
        "error": "ExceptionGroup",
        "message": "outer (3 sub-exceptions)",
        "exceptions": [of_inner, {"error": "TypeError", "message": "shallow"}, of_inner],
    }


def test_groups_in_groups_are_written_to_a_depth_of_a_hundred():
    group = ExceptionGroup("leaf", [ValueError("bottom")])
    for n in range(102):
        group = ExceptionGroup(f"level {n}", [group])
    written, depth = Execution(error=group).to_dict()["error"], 0
    while "exceptions" in written:
        (written,), depth = written["exceptions"], depth + 1
    assert depth == 101
    assert written == {
        "error": "ExceptionGroup",
        "message": "Max nesting depth (100) exceeded",
        "nested_count": 1,
    }


def test_a_group_inside_itself_is_written_once():
    group = ExceptionGroup("root", [ValueError("a")])
    assert Execution()._serialize_exception_group(group, _seen={id(group)}) == {
        "error": "ExceptionGroup",
        "message": "Circular reference detected",
    }
