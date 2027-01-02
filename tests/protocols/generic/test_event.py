# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An Execution: what it holds, how it reads and what of it is written."""

import asyncio

import pytest

from lionagi.ln import json_dumps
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


def test_a_group_with_a_cancellation_is_written_with_its_members():
    group = BaseExceptionGroup("ended", [asyncio.CancelledError("late"), ValueError("a")])
    assert Execution(error=group).to_dict()["error"] == {
        "error": "BaseExceptionGroup",
        "message": "ended (2 sub-exceptions)",
        "exceptions": [
            {"error": "CancelledError", "message": "late"},
            {"error": "ValueError", "message": "a"},
        ],
    }


def test_of_a_group_in_a_hundred_others_the_members_are_counted():
    """JSON writers and Python refuse what is nested too deep, and the error would not be written at all."""
    group = ValueError("deep")
    for _ in range(2_000):
        group = ExceptionGroup("g", [group])
    record = Execution(error=group).to_dict()
    json_dumps(record)
    written, levels = record["error"], 0
    while "exceptions" in written:
        (written,), levels = written["exceptions"], levels + 1
    assert levels == 100
    assert written == {
        "error": "ExceptionGroup",
        "message": "g (1 sub-exception)",
        "nested_count": 1,
    }
