# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Requested API launch settings and their effective context-fold fields."""

import math
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any, NamedTuple


def _integer(value: object, minimum: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _fraction(value: object, *, include_zero: bool = False) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    bounded = 0 <= value < 1 if include_zero else 0 < value <= 1
    return bounded and math.isfinite(value)


class _Setting(NamedTuple):
    accepts: Callable[[Any], bool]
    default: float | None = None
    fold_field: str | None = None


FOLD_AT = 0.8
FOLD_TARGET = 0.6
# Within this share of the cap below the fold line, a new tail mark is likely to go unread.
TAIL_MARGIN = 0.045
API_LAUNCH_SETTINGS = MappingProxyType(
    {
        "tool_result_max_chars": _Setting(lambda v: _integer(v, 1024)),
        "context_fold_at": _Setting(_fraction, FOLD_AT, "fold_at"),
        "context_fold_target": _Setting(_fraction, FOLD_TARGET, "target"),
        "context_fold_tail_margin": _Setting(
            lambda v: _fraction(v, include_zero=True), TAIL_MARGIN, "tail_margin"
        ),
        "prompt_caching": _Setting(lambda v: isinstance(v, bool)),
        "max_output_tokens": _Setting(lambda v: _integer(v, 1)),
    }
)


def _fold_settings(requested: Mapping[str, Any]) -> dict:
    return {
        rule.fold_field: rule.default if requested.get(key) is None else requested[key]
        for key, rule in API_LAUNCH_SETTINGS.items()
        if rule.fold_field is not None
    }
