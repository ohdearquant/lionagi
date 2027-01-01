# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The small helpers of lionagi.ln._utils; import_module and the dates have files of their own."""

import os.path
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from lionagi.ln import _utils


def test_now_is_in_utc():
    assert abs(_utils.now_utc() - datetime.now(UTC)) < timedelta(minutes=1)
    assert _utils.now_utc().tzinfo is UTC


def test_a_module_is_imported_from_its_package():
    assert _utils.import_module("os", "path") is os.path


@pytest.mark.parametrize(("name", "there"), [("json", True), ("no_such_package_1234", False)])
def test_whether_a_package_is_installed(name, there):
    assert _utils.is_import_installed(name) is there


def test_a_type_is_loaded_by_its_path_and_kept(monkeypatch):
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    assert _utils.load_type_from_string("lionagi.ln._utils.UUID") is UUID
    assert _utils._TYPE_CACHE == {"lionagi.ln._utils.UUID": UUID}
    assert _utils.load_type_from_string("lionagi.ln._utils.UUID") is UUID


@pytest.mark.parametrize(
    ("path", "told"),
    [
        (42, "Expected string"),
        ("bareword", "no module"),
        ("os.path.join", "not in allowed prefixes"),
        ("lionagi.ln._utils.DefinitelyNotHere", "Failed to load"),
        ("lionagi.ln._utils.now_utc", "is not a type"),
    ],
)
def test_a_path_that_gives_no_type_is_refused(path, told):
    with pytest.raises(ValueError, match=told):
        _utils.load_type_from_string(path)


def test_a_prefix_is_allowed_once_it_is_registered(monkeypatch):
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    monkeypatch.setattr(_utils, "_ALLOWED_MODULE_PREFIXES", {"lionagi."})
    with pytest.raises(ValueError, match="Prefix must end"):
        _utils.register_type_prefix("uuid")
    with pytest.raises(ValueError, match="not in allowed prefixes"):
        _utils.load_type_from_string("uuid.UUID")
    _utils.register_type_prefix("uuid.")
    assert _utils.load_type_from_string("uuid.UUID") is UUID


def test_to_uuid_reads_an_id_and_names_what_replaces_it():
    one = uuid4()
    for value in (one, str(one), SimpleNamespace(id=one), SimpleNamespace(id=str(one))):
        with pytest.warns(
            DeprecationWarning, match=r"protocols\.ids\.to_uuid.*canonical_id"
        ) as told:
            assert _utils.to_uuid(value) == one
        assert [w.filename for w in told] == [__file__]
    for value in (42, SimpleNamespace(id=42)):
        with pytest.warns(DeprecationWarning), pytest.raises(ValueError, match="Cannot get ID"):
            _utils.to_uuid(value)


def test_a_synchronized_method_holds_the_lock_of_its_object():
    class Counter:
        def __init__(self):
            self._lock = threading.Lock()
            self.value = 0

        @_utils.synchronized
        def add(self, n):
            assert self._lock.locked()
            self.value += n
            return self.value

    counter = Counter()
    assert (counter.add(5), counter.add(n=2)) == (5, 7)
    assert not counter._lock.locked()


def test_a_copy_is_deep_unless_asked_and_many_come_as_a_list():
    inner = [1]
    value = {"a": inner}
    assert _utils.copy(value) == value
    assert _utils.copy(value)["a"] is not inner
    assert _utils.copy(value, deep=False)["a"] is inner
    first, second = _utils.copy(value, num=2)
    assert first == second == value
    assert first is not second
    with pytest.raises(ValueError, match="at least 1"):
        _utils.copy(value, num=0)


@pytest.mark.parametrize(
    ("values", "dtype", "answer"),
    [
        ([], None, (True, None)),
        ([1, 2], None, (True, int)),
        ([1, "2"], None, (False, int)),
        ([1, 2], str, (False, str)),
        ({"a": 1, "b": 2}, None, (True, int)),
        ({"a": 1, "b": "2"}, None, (False, int)),
        ({"a": 1}, str, (False, str)),
    ],
)
def test_whether_all_values_have_one_type(values, dtype, answer):
    assert _utils.is_same_dtype(values, dtype, return_dtype=True) == answer
    assert _utils.is_same_dtype(values, dtype) is answer[0]
