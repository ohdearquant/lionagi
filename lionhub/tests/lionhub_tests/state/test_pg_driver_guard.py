# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A missing PostgreSQL driver skips a test on a developer machine and fails it under CI."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from .conftest import require_postgres_driver

_MISSING = "lionagi_test_no_such_postgres_driver"
_DRIVERS = frozenset({"asyncpg", "psycopg", "psycopg2"})
# Both outcomes are caught so a wrong one fails the test instead of becoming its own result:
# a skip escaping the first test would report it as skipped, which a CI run does not fail on.
_OUTCOMES = (pytest.fail.Exception, pytest.skip.Exception)


def test_a_missing_driver_fails_the_test_under_ci(monkeypatch):
    monkeypatch.setenv("CI", "true")
    with pytest.raises(_OUTCOMES) as outcome:
        require_postgres_driver(_MISSING)
    assert outcome.type is pytest.fail.Exception
    assert f"Postgres backend unavailable in CI: {_MISSING} not installed" in str(outcome.value)


def test_a_missing_driver_skips_the_test_outside_ci(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    with pytest.raises(_OUTCOMES) as outcome:
        require_postgres_driver(_MISSING)
    assert outcome.type is pytest.skip.Exception
    assert f"{_MISSING} not installed" in str(outcome.value)


def test_an_importable_driver_is_returned_under_ci(monkeypatch):
    monkeypatch.setenv("CI", "true")
    assert require_postgres_driver("json") is json


def _driver_importorskips(source: str) -> list[int]:
    """Line numbers of ``importorskip`` calls that name a PostgreSQL driver."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        first = node.args[0]
        if name == "importorskip" and isinstance(first, ast.Constant) and first.value in _DRIVERS:
            lines.append(node.lineno)
    return lines


def test_no_postgres_test_skips_on_a_missing_driver_through_importorskip():
    """``pytest.importorskip`` skips under CI too; these tests use ``require_postgres_driver``."""
    # The scan has to recognise the call it forbids, or an empty result proves nothing.
    assert _driver_importorskips('asyncpg = pytest.importorskip("asyncpg")\n') == [1]
    assert _driver_importorskips('pytest.importorskip("fastapi")\n') == []

    root = Path(__file__).parents[1]
    sources = sorted(root.rglob("*.py"))
    assert Path(__file__) in sources
    found = {
        str(path.relative_to(root)): hits
        for path in sources
        if (hits := _driver_importorskips(path.read_text(encoding="utf-8")))
    }
    assert found == {}
