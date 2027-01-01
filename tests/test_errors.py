# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The errors of lionagi: what each holds, what it is caught as, and that each is raised somewhere."""

import ast
from pathlib import Path

import pytest

from lionagi import _errors
from lionagi._errors import LionError


def test_an_error_has_a_text_details_a_status_and_a_cause():
    cause = ValueError("the first")
    error = LionError("it broke", details={"n": 1}, status_code=400, cause=cause)
    assert str(error) == error.message == "it broke"
    assert error.get_cause() is error.__cause__ is cause
    told = {"error": "LionError", "message": "it broke", "status_code": 400, "details": {"n": 1}}
    assert error.to_dict() == told
    assert error.to_dict(include_cause=True) == {**told, "cause": repr(cause)}

    bare = LionError()
    assert (bare.details, bare.get_cause()) == ({}, None)
    told = {"error": "LionError", "message": "LionAGI error", "status_code": 500}
    assert bare.to_dict(include_cause=True) == told


@pytest.mark.parametrize(
    ("name", "kinds", "status", "text"),
    [
        ("LionError", "Exception", 500, "LionAGI error"),
        ("NotFoundError", "LionError", 404, "Item not found"),
        ("OperationError", "LionError ValueError", 500, "LionAGI error"),
        ("ExecutionError", "LionError RuntimeError", 500, "LionAGI error"),
        ("RequestRefusedError", "ExecutionError", 403, "A hook refused the request"),
        ("ConfigurationError", "LionError ValueError", 500, "Invalid configuration"),
        (
            "EmptyOutgoingContentError",
            "LionError ValueError",
            500,
            "Assembled outgoing message content is empty",
        ),
        # no ValueError: raised in a validator, pydantic would wrap that with the whole input
        ("InputTokenCapError", "ExecutionError", 400, "Request input exceeds max_input_tokens"),
    ],
)
def test_each_is_caught_as_what_it_stands_on(name, kinds, status, text):
    kind = getattr(_errors, name)
    assert [base.__name__ for base in kind.__bases__] == kinds.split()
    error = kind()
    assert (error.status_code, str(error), error.message) == (status, text, text)
    assert (kind("why").message, kind("why", status_code=418).status_code) == ("why", 418)


def test_each_error_is_raised_or_stood_on():
    """An error nothing raises is one a program catches in vain (ADR-0147 Amendment 3)."""
    used = set()
    for path in Path(_errors.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                used |= {base.id for base in node.bases if isinstance(base, ast.Name)}
            elif isinstance(node, ast.Raise):
                used |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    offered = {getattr(_errors, name) for name in _errors.__all__}
    assert {getattr(_errors, name) for name in used if hasattr(_errors, name)} == offered
    assert len(offered) == 8 and _errors.ItemNotFoundError is _errors.NotFoundError
