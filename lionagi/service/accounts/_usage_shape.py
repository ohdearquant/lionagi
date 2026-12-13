# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Read provider-reported token counts and cache-write lifetimes without pricing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = ("CACHE_WRITE_LIFETIMES", "cache_write_split")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _read_usage_count(usage: Any, *keys: str, missing: int | None = None) -> int | None:
    """First valid provider count in alias order. Persisted counts fit a signed 64-bit integer."""
    if not isinstance(usage, Mapping):
        return missing
    for key in keys:
        if key in usage:
            missing = None
            value = usage[key]
            # Scalar records accept plain JSON integers and fit their signed storage column.
            if type(value) is int and _is_count(value) and value < 2**63:
                return value
    return missing


def _usage_token_counts(usage: Any, *, missing: int | None = None) -> tuple[int | None, int | None]:
    """Return provider input and output. Anthropic input excludes cache reads and writes."""
    return (
        _read_usage_count(usage, "input_tokens", "prompt_tokens", missing=missing),
        _read_usage_count(usage, "output_tokens", "completion_tokens", missing=missing),
    )


@dataclass(slots=True, eq=False, repr=False)
class _MessageUsage:
    """Read cumulative Messages usage for both settlement and display."""

    models: set[str] = field(default_factory=set)
    usage: dict[str, Any] = field(default_factory=dict)
    output_seen: bool = False
    output_valid: bool = False
    message_stop: bool = False
    conflicting_speed: bool = False

    def _observe_usage(self, kind: Any, reading: Any) -> None:
        if kind == "message_stop":
            self.message_stop = True
            return
        if kind not in ("message_start", "message_delta") or not isinstance(reading, dict):
            return
        if self.message_stop:
            # Settlement closed at the first stop. A later report cannot complete it.
            self.output_valid = False
            return
        if kind == "message_start":
            model = reading.get("model")
            if isinstance(model, str) and model:
                self.models.add(model)
        update = reading.get("usage")
        if not isinstance(update, dict):
            return
        speed = self.usage.get("speed")
        reported = update.get("speed")
        if reported is not None:
            if speed is not None and speed != reported:
                self.conflicting_speed = True
            speed = reported
        # A late start can contradict the speed but its placeholder counts
        # cannot replace cumulative counts already reported by a delta.
        if kind == "message_delta" or not self.output_seen:
            self.usage.update(update)
        if speed is not None:
            self.usage["speed"] = speed
        if kind == "message_delta" and "output_tokens" in update:
            self.output_seen = True
            self.output_valid = (
                type(update["output_tokens"]) is int and update["output_tokens"] >= 0
            )

    def _standard_speed(self) -> bool:
        return not self.conflicting_speed and self.usage.get("speed") in (None, "standard")

    def _can_estimate(self, model: str | None, usage: dict[str, Any]) -> bool:
        if self._standard_speed() and usage.get("speed") in (None, "standard"):
            return True
        return (
            self.message_stop
            and self.output_valid
            and not self.conflicting_speed
            and self.models == {model}
            and usage == {k: v for k, v in self.usage.items() if v is not None}
        )


# The two cache-write lifetimes a provider report may split by, in the order
# the split is returned as ``(five_minute, one_hour)``.
CACHE_WRITE_LIFETIMES = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
_SPLIT_KEYS = frozenset(CACHE_WRITE_LIFETIMES)


def cache_write_split(usage: Mapping[str, Any]) -> tuple[int, int] | None:
    """Read one provider report's cache-write lifetime split.

    Returns ``(five_minute, one_hour)`` as ints, or None when the report
    states a split that cannot be certified. Keys must be a subset of
    ``CACHE_WRITE_LIFETIMES``, each present value must be a non-negative int,
    an absent lifetime reads 0, and the two must sum exactly to the report's
    ``cache_creation_input_tokens``. A report with no ``cache_creation`` at all
    claims no split and returns ``(0, 0)``. See the cache-write lifetime rule
    in docs/internals/core.md (``session/``) for the consumer-facing meaning.
    """
    total = usage.get("cache_creation_input_tokens")
    split = usage.get("cache_creation")
    if split is None:
        return 0, 0
    if not isinstance(split, Mapping) or not set(split) <= _SPLIT_KEYS:
        return None
    if not _is_count(total):
        return None
    five_minute = split.get(CACHE_WRITE_LIFETIMES[0], 0)
    one_hour = split.get(CACHE_WRITE_LIFETIMES[1], 0)
    if not (_is_count(five_minute) and _is_count(one_hour)):
        return None
    if five_minute + one_hour != total:
        return None
    return five_minute, one_hour
