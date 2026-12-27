# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Params are built and compared by their fields."""

from __future__ import annotations

import dataclasses
import functools
import subprocess
import sys
import types
import typing
from dataclasses import FrozenInstanceError, dataclass
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, ClassVar
from uuid import UUID

import pytest

from lionagi import ln
from lionagi.ln import _structural as structural
from lionagi.ln.types import Meta, Params, Undefined, Unset


@dataclass(frozen=True)
class _Box:
    child: Any


class _Choice(Enum):
    FIRST = ("first", 1)


def test_params_default_factory_construction_remains_compatible():
    @dataclass(frozen=True, slots=True, init=False, eq=False)
    class Defaults(Params):
        first: int = 1
        second: tuple = dataclasses.field(default_factory=tuple)

    original = Defaults()
    updated = original.with_updates(first=2)
    assert (original.first, original.second, updated.first, updated.second) == (1, (), 2, ())


def test_ordinary_projection_stays_fields_first_for_callable_dataclasses():
    @dataclass(frozen=True)
    class CallableData:
        field: int

        def __call__(self):
            return self.field

    assert structural._structural_key(CallableData(1)) == structural._structural_key(
        CallableData(1)
    )
    assert structural._structural_key(CallableData(1)) != structural._structural_key(
        CallableData(2)
    )
    assert structural._structural_key(Meta("x", Unset)).hash_safe
