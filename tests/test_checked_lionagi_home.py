# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""``checked_lionagi_home`` returns an absolute home and refuses a relative one."""

from __future__ import annotations

from pathlib import Path

import pytest

from lionagi import _paths
from lionagi._errors import ConfigurationError


def test_an_absolute_home_is_returned_as_set(monkeypatch, tmp_path):
    monkeypatch.setattr(_paths, "LIONAGI_HOME", tmp_path / "home")

    assert _paths.checked_lionagi_home("the records") == tmp_path / "home"


def test_a_home_written_with_a_tilde_is_returned_expanded(monkeypatch):
    # The module expands a leading ``~`` when it reads the environment, as it always has.
    monkeypatch.setattr(_paths, "LIONAGI_HOME", Path("~/lionagi-home").expanduser())

    assert _paths.checked_lionagi_home("the records") == Path.home() / "lionagi-home"


@pytest.mark.parametrize("value", ["relative-home", "./home", "nested/.lionagi"])
def test_a_relative_home_is_refused_naming_the_value_and_the_state(monkeypatch, value):
    monkeypatch.setattr(_paths, "LIONAGI_HOME", Path(value))

    with pytest.raises(_paths.LionagiHomeRelativeError) as caught:
        _paths.checked_lionagi_home("the probe records")

    assert isinstance(caught.value, ConfigurationError)
    assert caught.value.home == Path(value)
    assert caught.value.what == "the probe records"
    assert f"LIONAGI_HOME is {str(Path(value))!r}, a relative path" in str(caught.value)
    assert "the probe records would be read from" in str(caught.value)


def test_the_home_is_read_at_the_call_not_at_import(monkeypatch, tmp_path):
    monkeypatch.setattr(_paths, "LIONAGI_HOME", tmp_path / "first")
    assert _paths.checked_lionagi_home("the records") == tmp_path / "first"

    monkeypatch.setattr(_paths, "LIONAGI_HOME", Path("relative-home"))
    with pytest.raises(_paths.LionagiHomeRelativeError):
        _paths.checked_lionagi_home("the records")
